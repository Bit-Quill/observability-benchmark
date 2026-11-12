# SPDX-License-Identifier: Apache-2.0
"""TC-CAL-01 driver floor: no-op round trips on both engines (OS-OPT signed `GET /`, ClickHouse `SELECT 1`), and a
cross-check of the driver clock against curl (`time_total`) for a few queries on reused connections.

The cross-check runs curl, then the driver, then curl again on the same endpoint (one ClickHouse node for both), so
a server drift between passes shows in the two curl passes instead of being blamed on the driver. The driver agrees
when its median lies between the two curl medians or within max(5%, 1 ms) of the nearer one.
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


def _driver(backend, fn, n):
    ms, errors = [], 0
    for i in range(n):
        r = fn(i)
        if r.status == "ok":
            ms.append((r.t_end_ns - r.t_start_ns) / 1e6)
        else:
            errors += 1
    return ms, errors


def _curl(blocks: list, n: int) -> list:
    """Run curl once with n request blocks (connection reused across blocks) -> time_total per request in ms."""
    with tempfile.TemporaryDirectory() as td:
        cfg = Path(td) / "curl.cfg"
        with open(cfg, "w") as f:
            os.chmod(cfg, 0o600)
            for i in range(n):
                for line in blocks:
                    f.write(line + "\n")
                f.write('write-out = "%{time_total}\\n"\noutput = "/dev/null"\nsilent\n')
                if i < n - 1:
                    f.write("next\n")
        p = subprocess.run(["curl", "-K", str(cfg)], capture_output=True, text=True, timeout=1800)
    return [float(x) * 1000 for x in p.stdout.split() if x.strip()]


def _q(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def curl_os(env, http, path, body: bytes, n):
    import boto3
    c = boto3.Session().get_credentials().get_frozen_credentials()
    with tempfile.NamedTemporaryFile("wb", delete=False, suffix=".json") as bf:
        bf.write(body)
    try:
        blocks = [f"url = {_q(http.endpoint + path)}", f"aws-sigv4 = {_q('aws:amz:' + env['region'] + ':es')}",
                  f"user = {_q(c.access_key + ':' + c.secret_key)}", 'header = "Content-Type: application/json"',
                  'header = "Accept-Encoding: identity"', f"data-binary = {_q('@' + bf.name)}"]
        if c.token:
            blocks.append(f"header = {_q('x-amz-security-token: ' + c.token)}")
        return _curl(blocks, n)
    finally:
        os.unlink(bf.name)


def curl_ch(env, chhttp, host, sql, database, n):
    with tempfile.NamedTemporaryFile("w", delete=False, suffix=".sql") as bf:
        bf.write(sql)
    try:
        url = f"https://{host}:{chhttp.port}/?database={database}&default_format=JSONCompact"
        blocks = [f"url = {_q(url)}", f"cacert = {_q(env['ch']['ca_file'])}",
                  f"header = {_q('X-ClickHouse-User: ' + chhttp.user)}",
                  f"header = {_q('X-ClickHouse-Key: ' + chhttp.password)}", 'header = "Accept-Encoding: identity"',
                  f"data-binary = {_q('@' + bf.name)}"]
        return _curl(blocks, n)
    finally:
        os.unlink(bf.name)


def agree(d, c1, c2=None):
    md = statistics.median(d)
    cs = [statistics.median(c1)] + ([statistics.median(c2)] if c2 else [])
    lo, hi = min(cs), max(cs)
    if lo <= md <= hi:
        return True, round(md, 3), [round(x, 3) for x in cs]
    near = lo if md < lo else hi
    return abs(md - near) <= max(0.05 * max(md, near), 1.0), round(md, 3), [round(x, 3) for x in cs]


def cal01(env: dict, out_dir: str, *, n_noop: int = 1000, n_cross: int = 100, cross: dict | None = None) -> dict:
    """cross: {"os": [(query_id, ppl_text), ...], "ch": [(query_id, sql), ...]}"""
    from ..backends.chhttp import ChBackend
    from ..backends.ppl import PplBackend
    osb, chb = PplBackend(env), ChBackend(env)
    out = {"test": "TC-CAL-01", "noop": {}, "cross": []}
    for name, b in (("os", osb), ("ch", chb)):
        ms, err = _driver(b, lambda i, b=b: b.noop(), n_noop)
        out["noop"][name] = {**summarize(ms), "errors": err}
    for qid, text in (cross or {}).get("os", []):
        body = json.dumps({"query": text}).encode()
        c1 = curl_os(env, osb.http, osb.path, body, n_cross)
        dms, err = _driver(osb, lambda i: osb.execute(text, timeout_s=60, query_id=f"cal-{qid}-{i}", capture=False),
                           n_cross)
        c2 = curl_os(env, osb.http, osb.path, body, n_cross)
        ok = agree(dms, c1, c2)[0] if dms and c1 and c2 else False
        out["cross"].append({"system": "os", "query": qid, "driver": summarize(dms), "curl_before": summarize(c1),
                             "curl_after": summarize(c2), "errors": err, "agree": ok})
    for qid, sql in (cross or {}).get("ch", []):
        host = chb.http.hosts[0]
        pinned = ChBackend(env, database=chb.database, pin_host=host)
        c1 = curl_ch(env, chb.http, host, sql, chb.database, n_cross)
        dms, err = _driver(pinned, lambda i: pinned.execute(sql, timeout_s=60, query_id=f"cal-{qid}-{i}",
                                                            capture=False), n_cross)
        c2 = curl_ch(env, chb.http, host, sql, chb.database, n_cross)
        ok = agree(dms, c1, c2)[0] if dms and c1 and c2 else False
        out["cross"].append({"system": "ch", "query": qid, "host": host, "driver": summarize(dms),
                             "curl_before": summarize(c1), "curl_after": summarize(c2), "errors": err, "agree": ok})
    out["pass"] = all(c["agree"] for c in out["cross"]) and all(v.get("errors") == 0 for v in out["noop"].values())
    d = Path(out_dir) / "env"
    d.mkdir(parents=True, exist_ok=True)
    (d / "cal01.json").write_text(json.dumps(out, indent=1))
    return out
