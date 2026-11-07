# SPDX-License-Identifier: Apache-2.0
"""TC-CAL-01 driver floor: no-op round trips on both engines (OS-OPT signed `GET /`, ClickHouse `SELECT 1`), and a
cross-check of the driver clock against curl (`time_total`) for a few queries on reused connections. The two agree
when their medians differ by at most max(5%, 1 ms).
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


def agree(a, b):
    ma, mb = statistics.median(a), statistics.median(b)
    return abs(ma - mb) <= max(0.05 * max(ma, mb), 1.0), round(ma, 3), round(mb, 3)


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
        dms, err = _driver(osb, lambda i: osb.execute(text, timeout_s=60, query_id=f"cal-{qid}-{i}", capture=False),
                           n_cross)
        cms = curl_os(env, osb.http, osb.path, json.dumps({"query": text}).encode(), n_cross)
        ok, md, mc = agree(dms, cms) if dms and cms else (False, None, None)
        out["cross"].append({"system": "os", "query": qid, "driver": summarize(dms), "curl": summarize(cms),
                             "errors": err, "agree": ok})
    for qid, sql in (cross or {}).get("ch", []):
        host = chb.http.hosts[0]
        dms, err = _driver(chb, lambda i: chb.execute(sql, timeout_s=60, query_id=f"cal-{qid}-{i}", capture=False),
                           n_cross)
        cms = curl_ch(env, chb.http, host, sql, chb.database, n_cross)
        ok, md, mc = agree(dms, cms) if dms and cms else (False, None, None)
        out["cross"].append({"system": "ch", "query": qid, "driver": summarize(dms), "curl": summarize(cms),
                             "errors": err, "agree": ok,
                             "note": "driver round-robins the nodes; curl uses the first node"})
    out["pass"] = all(c["agree"] for c in out["cross"]) and all(v.get("errors") == 0 for v in out["noop"].values())
    d = Path(out_dir) / "env"
    d.mkdir(parents=True, exist_ok=True)
    (d / "cal01.json").write_text(json.dumps(out, indent=1))
    return out
