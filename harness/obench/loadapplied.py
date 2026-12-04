# SPDX-License-Identifier: Apache-2.0
"""D-448: whether a rerun's load-setting override (D-437, D-446) reached the load, read from the attempt's own load
records (no engine access, no pyarrow).

The rerun record and the load result hold what was asked for; each client's loader reads the job's env file, so a key
reached it only when the client's records show it: `worker.json` `loader_effective` (D-448), else `jobs.json`
`loader_override` (D-447; a jobs.json without it means none). `os_index_settings` is read from `created-indices.json`
(`override_settings` per index, D-390). A key is applied when every client (every index) shows the requested value.
Each client's bulk requests and whole-bulk re-sends (D-176, D-278) are counted, so a reader sees whether the cap
mattered."""
from __future__ import annotations

import glob
import json
import os

# D-176 (obench.loaders.os_bulk.BULK_RESEND_CAP, BULK_RESEND_FLOOR; a test pins them equal): the re-send cap a client
# has after `requests` bulk requests
D176_CAP, D176_FLOOR = 50, 10
CLIENT_KEYS = ("os_bulk_mb", "os_bulk_resend_cap")
INDEX_KEYS = ("os_index_settings",)


def d176_cap(requests: int) -> int:
    return min(D176_CAP, max(D176_FLOOR, int(requests) // 100))


def _rj(p):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def client_dirs(ad: str) -> dict:
    """{client: [client dirs]} of an attempt's load: load/client-* and each later group's load/group*/client-*."""
    out = {}
    for c in sorted(glob.glob(os.path.join(ad, "load", "client-*")) +
                    glob.glob(os.path.join(ad, "load", "group*", "client-*"))):
        if os.path.isdir(c):
            out.setdefault(os.path.basename(c)[len("client-"):], []).append(c)
    return out


def _received(cdir: str):
    """The override keys one client dir shows its loader received, with where that is read; None when the dir has
    neither record."""
    w = _rj(os.path.join(cdir, "worker.json"))
    if isinstance(w, dict) and isinstance(w.get("loader_effective"), dict):
        return dict(w["loader_effective"].get("loader_override") or {}), "worker.json"
    j = _rj(os.path.join(cdir, "jobs.json"))
    if isinstance(j, dict):
        return dict(j.get("loader_override") or {}), "jobs.json"
    return None, None


def _counts(cdir: str) -> tuple:
    """(bulk requests, whole-bulk re-sends) of one client dir's request records."""
    n = rs = 0
    for p in sorted(glob.glob(os.path.join(cdir, "bulks-*.jsonl"))):
        with open(p, encoding="utf-8", errors="replace") as f:
            for ln in f:
                if not ln.strip():
                    continue
                n += 1
                if "re-sent" in ln:
                    try:
                        if json.loads(ln).get("outcome") == "re-sent":
                            rs += 1
                    except ValueError:
                        pass
    return n, rs


def _created(ad: str) -> list:
    out = []
    for p in sorted(set(glob.glob(os.path.join(ad, "created-indices.json")) +
                        glob.glob(os.path.join(ad, "load", "created-indices.json")) +
                        glob.glob(os.path.join(ad, "load", "group*", "created-indices.json")))):
        recs = _rj(p)
        out += [r for r in recs or [] if isinstance(r, dict) and r.get("created")]
    return out


def status(ad: str, requested: dict) -> dict | None:
    """{requested, applied, not_applied, reason, clients} of one attempt folder; None without a request.
    reason (when something is not applied): `not_passed` (the clients' records show the loader got no such
    value), `no_record` (the attempt holds no client record of its load)."""
    if not requested:
        return None
    clients, applied, missing = {}, {}, {}
    seen = {}
    for c, dirs in client_dirs(ad).items():
        n = rs = 0
        got, src = None, None
        for d in dirs:
            g, s_ = _received(d)
            if g is not None:
                got, src = dict(got or {}, **g), s_
            a, b = _counts(d)
            n, rs = n + a, rs + b
        clients[c] = {"requests": n, "resent": rs, "d176_cap": d176_cap(n),
                      "received": got, "record": src}
        seen[c] = got
    for k, v in sorted(requested.items()):
        if k in INDEX_KEYS:
            cr = _created(ad)
            ok = bool(cr) and all((r.get("override_settings") or {}) == v for r in cr)
        else:
            ok = bool(seen) and all(g is not None and g.get(k) == v for g in seen.values())
        (applied if ok else missing)[k] = v
    out = {"requested": dict(requested), "applied": applied, "not_applied": missing, "clients": clients}
    if missing:
        out["reason"] = "not_passed" if any(g is not None for g in seen.values()) else "no_record"
    return out


def current_attempt(unit_dir: str) -> tuple:
    """(attempt folder, attempt record) of a unit's current attempt, (None, {}) when the unit has none."""
    top = _rj(os.path.join(unit_dir, "manifest.json")) or {}
    atts = top.get("attempts") or []
    cur = top.get("current") or (atts[-1].get("attempt") if atts else None)
    if cur is None:
        return None, {}
    att = next((a for a in atts if a.get("attempt") == cur), atts[-1] if atts else {})
    return os.path.join(unit_dir, "a%s" % cur), att


def requested_of(result: dict | None, attempt: dict | None) -> dict:
    """What a rerun asked its load to run with: the load result's loader_setting keys (D-437), else the attempt
    record's loader_override (a load without a result)."""
    from .loadoverride import LOADER_OVERRIDE
    ls = (result or {}).get("loader_setting") or {}
    got = {k: ls[k] for k in sorted(LOADER_OVERRIDE) if k in ls}
    return got or dict((attempt or {}).get("loader_override") or {})


def requested_for(system: str, result: dict | None, attempt: dict | None) -> dict:
    """D-458: requested_of for one load unit; {} for a ClickHouse unit, since every LOADER_OVERRIDE key is an
    OpenSearch loader setting (its loader_setting may still copy them from the run env)."""
    return requested_of(result, attempt) if system == "os" else {}


def source(run_dir: str, attempt: dict | None) -> str:
    """D-458: where a load's override came from: `job` when the attempt record holds none (conductor.rerun writes
    it, D-437) and the run env (env.redacted.json) `loader` holds override keys (the job's `params.loader_override`,
    D-455); else `rerun`."""
    if (attempt or {}).get("loader_override"):
        return "rerun"
    from .loadoverride import of
    env = _rj(os.path.join(run_dir or "", "env.redacted.json"))
    return "job" if isinstance(env, dict) and of(env) else "rerun"


def not_applied_text(st: dict, override_text, name: str) -> str:
    """The plain sentence of a request that did not reach the load (both views and the three-system page); D-458:
    a job's own override (`st["source"]` "job") is named as set for the job."""
    na = st["not_applied"]
    job = st.get("source") == "job"
    keys = set(na)
    why = []
    if keys & set(CLIENT_KEYS):
        why.append("the loader code of that attempt did not pass it to the clients (D-447)"
                   if st.get("reason") == "not_passed" else
                   "no client record of that attempt's load shows its loaders received it")
    if keys & set(INDEX_KEYS):
        why.append("the created-indices record of that attempt does not show the index settings")
    ran = []
    if "os_bulk_resend_cap" in na:
        ran.append("the D-176 re-send rule (per client min(50, max(10, bulk requests / 100)))")
    if "os_bulk_mb" in na:
        ran.append("the frozen loader setting's OpenSearch bulk size" if job else "the job's OpenSearch bulk size")
    if "os_index_settings" in na:
        ran.append("the layout's index settings")
    cl = "; ".join("client %s: %s whole-bulk re-sends of %s bulk requests (D-176 cap at that count: %d)" % (
        c, "{:,}".format(v["resent"]), "{:,}".format(v["requests"]), v["d176_cap"])
        for c, v in sorted((st.get("clients") or {}).items()))
    return ("%s: %s was %s and not applied: %s. The load ran with %s instead%s. %s" % (
        name, override_text(na, "job") if job else override_text(na),
        "set for the job (D-455)" if job else "requested", "; ".join(why), " and ".join(ran),
        " (the other settings of the override were applied)" if st.get("applied") else "",
        ("Whole-bulk re-sends the load records show: %s." % cl) if cl else
        "The attempt holds no request records of its load.")).rstrip()
