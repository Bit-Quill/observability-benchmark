# SPDX-License-Identifier: Apache-2.0
"""D-171: latency from this host to an HTTPS endpoint, run by deploy/az-probe.sh on each probe instance (Python
standard library only).

  python3 az_probe_remote.py --url https://HOST [--auth-file F] [--n 300] [--out result.json]

Measured n times each, one at a time:
  tcp_connect   TCP connect to HOST:443 (a new socket each time)
  tls_handshake the TLS handshake on a new TCP connection (the connect time is not included)
  get_root      `GET /` on one kept-alive TLS connection, with HTTP Basic from --auth-file
  get_health    `GET /_cluster/health` on the same kind of connection
The result has p50, p90, p99, min, max and mean in milliseconds and the HTTP status counts. The credentials file
({"user", "password"}, mode 600) is read once and never printed; the response bodies are not kept.
"""
from __future__ import annotations

import argparse
import base64
import http.client
import json
import os
import socket
import ssl
import stat
import time
from urllib.parse import urlsplit


def pct(v, p):
    if not v:
        return None
    s = sorted(v)
    k = (len(s) - 1) * p / 100.0
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    return round(s[lo] + (s[hi] - s[lo]) * (k - lo), 3)


def summary(ms, errors, statuses=None):
    out = {"n": len(ms), "errors": errors, "p50": pct(ms, 50), "p90": pct(ms, 90), "p99": pct(ms, 99),
           "min": round(min(ms), 3) if ms else None, "max": round(max(ms), 3) if ms else None,
           "mean": round(sum(ms) / len(ms), 3) if ms else None}
    if statuses is not None:
        out["http_status"] = statuses
    return out


def auth_header(path):
    if not path:
        return {}
    if stat.S_IMODE(os.stat(path).st_mode) & 0o077:
        raise SystemExit("%s must be mode 600" % path)
    d = json.load(open(path))
    return {"Authorization": "Basic " + base64.b64encode(("%s:%s" % (d["user"], d["password"])).encode()).decode()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--auth-file")
    ap.add_argument("--n", type=int, default=300)
    ap.add_argument("--gap-s", type=float, default=0.02)
    ap.add_argument("--out")
    a = ap.parse_args()
    u = urlsplit(a.url)
    host, port = u.hostname, u.port or 443
    ctx = ssl.create_default_context()
    hdr = dict(auth_header(a.auth_file), **{"Accept-Encoding": "identity"})
    res = {"n": a.n}
    ms, err = [], 0
    for _ in range(a.n):
        t0 = time.perf_counter()
        try:
            s = socket.create_connection((host, port), timeout=10)
            ms.append((time.perf_counter() - t0) * 1e3)
            s.close()
        except OSError:
            err += 1
        time.sleep(a.gap_s)
    res["tcp_connect"] = summary(ms, err)
    ms, err = [], 0
    for _ in range(a.n):
        try:
            s = socket.create_connection((host, port), timeout=10)
            t0 = time.perf_counter()
            t = ctx.wrap_socket(s, server_hostname=host)
            ms.append((time.perf_counter() - t0) * 1e3)
            res["tls_version"] = t.version()
            t.close()
        except (OSError, ssl.SSLError):
            err += 1
        time.sleep(a.gap_s)
    res["tls_handshake"] = summary(ms, err)
    for key, path in (("get_root", "/"), ("get_health", "/_cluster/health")):
        c = http.client.HTTPSConnection(host, port, context=ctx, timeout=20)
        ms, err, st = [], 0, {}
        c.request("GET", path, headers=hdr)          # warm the connection: not counted
        c.getresponse().read()
        for _ in range(a.n):
            t0 = time.perf_counter()
            try:
                c.request("GET", path, headers=hdr)
                r = c.getresponse()
                r.read()
                ms.append((time.perf_counter() - t0) * 1e3)
                st[str(r.status)] = st.get(str(r.status), 0) + 1
            except (OSError, http.client.HTTPException):
                err += 1
                c.close()
                c = http.client.HTTPSConnection(host, port, context=ctx, timeout=20)
            time.sleep(a.gap_s)
        c.close()
        res[key] = summary(ms, err, st)
    txt = json.dumps(res, indent=1)
    if a.out:
        open(a.out, "w").write(txt)
    print(txt)


if __name__ == "__main__":
    main()
