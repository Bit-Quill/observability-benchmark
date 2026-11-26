# SPDX-License-Identifier: Apache-2.0
"""TC-CAL-01 driver floor: no-op round trips on both engines (OS-OPT signed `GET /`, ClickHouse `SELECT 1`), and a
cross-check of the driver clock against curl (`time_total`) for a few queries on reused connections.

The cross-check runs curl, then the driver, then curl again on the same endpoint (one ClickHouse node for both), so
a server drift between passes shows in the two curl passes instead of being blamed on the driver. The rule is
one-sided: the driver agrees unless its median is above the slower curl median by more than max(5%, 1 ms) (the plan's
`agree_pct`/`agree_ms`). A driver faster than curl agrees, and the difference is recorded: the check exists to catch a
driver that adds time of its own, and curl's own per-request overhead (a new process reading its config, writing its
report) is not the driver's.

Any request of the cross-check that fails (a driver error, a curl request with a non-2xx answer or none) makes it
disagree and is counted in `request_errors`; TC-CAL-01 then ends with status `error` (drivers/calibrate.py), so a
cross-check that never compared answers can not end done.
"""
from __future__ import annotations

import json
import os
import statistics
import subprocess
import tempfile
from pathlib import Path


def pct(xs, p):
    xs = sorted(xs)
    if not xs:
        return None
    k = (len(xs) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def summarize(ms):
    return {"n": len(ms), "p50_ms": round(pct(ms, 0.5), 3), "p99_ms": round(pct(ms, 0.99), 3),
            "min_ms": round(min(ms), 3), "max_ms": round(max(ms), 3)} if ms else {"n": 0}


def _driver(backend, fn, n, record=None):
    """n driver requests fn(0..n-1) -> (latencies in ms of the ok ones, number of the others). record(i, result), when
    given, gets every result (TC-CAL-01 writes them to requests.parquet, where G-07 counts them)."""
    ms, errors = [], 0
    for i in range(n):
        r = fn(i)
        if record is not None:
            record(i, r)
        if r.status == "ok":
            ms.append((r.t_end_ns - r.t_start_ns) / 1e6)
        else:
            errors += 1
    return ms, errors


def passes(text, n: int) -> tuple[list, list, list]:
    """The texts of the three A/B/A passes (curl before, driver, curl after), n each. text is one string, repeated in
    every pass, or a list of 3n strings (D-94 unique texts: each pass runs n texts of its own)."""
    if isinstance(text, str):
        return [text] * n, [text] * n, [text] * n
    t = list(text)
    if len(t) < 3 * n:
        raise ValueError("cross-check needs %d texts (3 passes of %d), got %d" % (3 * n, n, len(t)))
    return t[:n], t[n:2 * n], t[2 * n:3 * n]


def _curl(blocks: list, bodies: list) -> tuple[list, int]:
    """Run curl once with one request per body file (connection reused across requests) -> (time_total in ms of each
    2xx response, number of other responses). A non-2xx response is not timed: an engine that rejects the request
    answers faster than one that runs it."""
    with tempfile.TemporaryDirectory() as td:
        cfg = Path(td) / "curl.cfg"
        with open(cfg, "w") as f:
            os.chmod(cfg, 0o600)
            for i, body in enumerate(bodies):
                for line in blocks:
                    f.write(line + "\n")
                f.write(f"data-binary = {_q('@' + body)}\n")
                f.write('write-out = "%{http_code} %{time_total}\\n"\noutput = "/dev/null"\nsilent\n')
                if i < len(bodies) - 1:
                    f.write("next\n")
        p = subprocess.run(["curl", "-K", str(cfg)], capture_output=True, text=True, timeout=1800)
    ms, bad = [], 0
    for line in p.stdout.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        if parts[0].startswith("2"):
            ms.append(float(parts[1]) * 1000)
        else:
            bad += 1
    return ms, bad + max(0, len(bodies) - len(ms) - bad)


def _bodies(td: str, texts: list, suffix: str) -> list:
    """Write each request body to a file of its own in td -> the paths, in request order."""
    paths = []
    for i, t in enumerate(texts):
        p = os.path.join(td, "b%05d%s" % (i, suffix))
        with open(p, "wb") as f:
            f.write(t if isinstance(t, bytes) else t.encode())
        paths.append(p)
    return paths


def _q(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def curl_os(env, http, path, bodies: list) -> tuple[list, int]:
    """bodies: the JSON request bodies (bytes), one request each. The same authentication as the driver's client:
    SigV4 for a domain of the stack, HTTP Basic from its mode-600 file for an external one (D-175); the credentials
    are written only into the client config, mode 600 in a temporary directory that is removed after the call."""
    auth_file = getattr(http, "basic_auth_file", None)
    if auth_file:
        from ..backends.ppl import read_basic_auth
        name, secret = read_basic_auth(auth_file)
        with tempfile.TemporaryDirectory() as td:
            blocks = [f"url = {_q(http.endpoint + path)}", "basic", "user = " + _q(name + ":" + secret),
                      'header = "Content-Type: application/json"', 'header = "Accept-Encoding: identity"']
            return _curl(blocks, _bodies(td, bodies, ".json"))
    import boto3
    c = boto3.Session().get_credentials().get_frozen_credentials()
    with tempfile.TemporaryDirectory() as td:
        blocks = [f"url = {_q(http.endpoint + path)}", f"aws-sigv4 = {_q('aws:amz:' + env['region'] + ':es')}",
                  f"user = {_q(c.access_key + ':' + c.secret_key)}", 'header = "Content-Type: application/json"',
                  'header = "Accept-Encoding: identity"']
        if c.token:
            blocks.append(f"header = {_q('x-amz-security-token: ' + c.token)}")
        return _curl(blocks, _bodies(td, bodies, ".json"))


def curl_ch(env, chhttp, host, sqls: list, database) -> tuple[list, int]:
    """sqls: the SQL texts, one request each."""
    with tempfile.TemporaryDirectory() as td:
        url = f"https://{host}:{chhttp.port}/?database={database}&default_format=JSONCompact"
        blocks = [f"url = {_q(url)}", f"cacert = {_q(env['ch']['ca_file'])}",
                  f"header = {_q('X-ClickHouse-User: ' + chhttp.user)}",
                  f"header = {_q('X-ClickHouse-Key: ' + chhttp.password)}", 'header = "Accept-Encoding: identity"']
        return _curl(blocks, _bodies(td, sqls, ".sql"))


def agree(d, c1, c2=None, pct: float = 0.05, ms: float = 1.0):
    """(agrees, driver median, curl medians): one-sided, the driver fails only when its median is above the slower
    curl median by more than max(pct of the larger median, ms)."""
    md = statistics.median(d)
    cs = [statistics.median(c1)] + ([statistics.median(c2)] if c2 else [])
    hi = max(cs)
    return md - hi <= max(pct * max(md, hi), ms), round(md, 3), [round(x, 3) for x in cs]


def difference(d, c1, c2=None) -> dict:
    """Where the driver median lies against the curl medians: `side` slower (above both), faster (below both) or
    between, and `driver_minus_curl_ms` against the nearer curl median (0 when between)."""
    md = statistics.median(d)
    cs = [statistics.median(c1)] + ([statistics.median(c2)] if c2 else [])
    lo, hi = min(cs), max(cs)
    if md > hi:
        return {"side": "slower", "driver_minus_curl_ms": round(md - hi, 3)}
    if md < lo:
        return {"side": "faster", "driver_minus_curl_ms": round(md - lo, 3)}
    return {"side": "between", "driver_minus_curl_ms": 0.0}


def cross_database(env: dict, system: str) -> str:
    """The database the cross-check's ClickHouse texts run in: the schema's (exporter or ClickStack); D-361: the W2
    database in a W2 run, whose queries read the W2 table there (as backends.chhttp.make's backend does)."""
    from ..chschema import W2, database, database_for
    from ..env import names
    nm = names(env)
    return database_for(nm, system, W2) if env.get("workload") == "w2" else database(nm, system)


def cal01(env: dict, out_dir: str, *, n_noop: int = 1000, n_cross: int = 100, cross: dict | None = None,
          agree_pct: float = 5.0, agree_ms: float = 1.0, record=None) -> dict:
    """cross: {"os": [(query_id, ppl_text), ...], "ch": [(query_id, sql), ...]}; agree_pct/agree_ms: the tolerance
    of the one-sided rule (agree()); record(query_id, i, result) gets every driver request of the cross-check."""
    from ..backends.chhttp import ChBackend
    from ..backends.ppl import PplBackend
    osb, chb = PplBackend(env), ChBackend(env)
    out = {"test": "TC-CAL-01", "noop": {}, "cross": [], "rule": "one-sided: driver p50 - slower curl p50 <= "
           "max(%g%%, %g ms)" % (agree_pct, agree_ms)}
    for name, b in (("os", osb), ("ch", chb)):
        ms, err = _driver(b, lambda i, b=b: b.noop(), n_noop)
        out["noop"][name] = {**summarize(ms), "errors": err}

    def entry(system, qid, dms, err, c1, e1, c2, e2, **extra):
        compared = bool(dms and c1 and c2) and not (err or e1 or e2)
        e = {"system": system, "query": qid, **extra, "driver": summarize(dms), "curl_before": summarize(c1),
             "curl_after": summarize(c2), "errors": err, "curl_errors": e1 + e2, "request_errors": err + e1 + e2,
             "agree": agree(dms, c1, c2, agree_pct / 100.0, agree_ms)[0] if compared else False}
        if dms and c1 and c2:
            e.update(difference(dms, c1, c2))
        return e

    def rec(qid):
        return None if record is None else (lambda i, r: record(qid, i, r))

    for qid, text in (cross or {}).get("os", []):
        before, drv, after = passes(text, n_cross)
        c1, e1 = curl_os(env, osb.http, osb.path, [json.dumps({"query": t}).encode() for t in before])
        dms, err = _driver(osb, lambda i: osb.execute(drv[i], timeout_s=60, query_id=f"cal-{qid}-{i}",
                                                      capture=False), n_cross, rec(qid))
        c2, e2 = curl_os(env, osb.http, osb.path, [json.dumps({"query": t}).encode() for t in after])
        out["cross"].append(entry("os", qid, dms, err, c1, e1, c2, e2))
    for chs in ("ch", "cs"):           # the two ClickHouse schemas: the same nodes, each its own database
        db = cross_database(env, chs)
        for qid, sql in (cross or {}).get(chs, []):
            before, drv, after = passes(sql, n_cross)
            host = chb.http.hosts[0]
            pinned = ChBackend(env, database=db, pin_host=host)
            c1, e1 = curl_ch(env, chb.http, host, before, db)
            dms, err = _driver(pinned, lambda i: pinned.execute(drv[i], timeout_s=60, query_id=f"cal-{qid}-{i}",
                                                                capture=False), n_cross, rec(qid))
            c2, e2 = curl_ch(env, chb.http, host, after, db)
            out["cross"].append(entry(chs, qid, dms, err, c1, e1, c2, e2, host=host))
    out["request_errors"] = sum(c["request_errors"] for c in out["cross"])
    out["pass"] = all(c["agree"] for c in out["cross"]) and all(v.get("errors") == 0 for v in out["noop"].values())
    d = Path(out_dir) / "env"
    d.mkdir(parents=True, exist_ok=True)
    (d / "cal01.json").write_text(json.dumps(out, indent=1))
    return out
