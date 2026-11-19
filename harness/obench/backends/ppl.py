# SPDX-License-Identifier: Apache-2.0
"""OpenSearch PPL backend: SigV4-signed HTTPS requests to an Amazon OpenSearch Service domain endpoint.

Latency is the client round trip: the monotonic clock starts after the request is signed (signing is the same for
every request and is not part of the server's work) and stops after the full response body has been read. Responses
are requested uncompressed (`Accept-Encoding: identity`) so decompression cost does not differ between clients.
"""
from __future__ import annotations

import json
import time
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import requests

from . import pool
from .base import Result

# "rejected execution of": PPL wraps a full search thread-pool queue in an HTTP 500 "internal problem" whose details
# carry the executor's own text, not the exception type
REJECT_MARKERS = ("circuit_breaking_exception", "rejected_execution_exception", "too_many_requests",
                  "rejected execution of")


def instance_session_creds(tries: int = 10):
    """The boto3 session's signing identity, retried: with many loader processes starting at once the instance
    metadata service can answer slowly, and boto3 then returns None instead of raising."""
    import boto3
    for i in range(tries):
        c = boto3.Session().get_credentials()
        if c is not None:
            return c
        time.sleep(min(0.5 * 2 ** i, 8.0))
    raise RuntimeError("no signing identity after %d attempts (instance metadata service)" % tries)


def _encode_query(path: str) -> str:
    """`path` with each query name and value percent-encoded once; an already encoded one is unchanged and `+` is a
    literal plus. botocore signs the query as written and the service signs it encoded: `h=a,b` unencoded is a 403."""
    p = urlsplit(path)
    if not p.query:
        return path
    q = "&".join("=".join(quote(unquote(x), safe="-_.~") for x in kv.split("=", 1)) for kv in p.query.split("&"))
    return urlunsplit(("", "", p.path, q, ""))


class OsHttp:
    """Pooled HTTPS session to one domain endpoint with per-request SigV4 signing (service `es`). The pool keeps the
    default 10 connections until `size_pool` grows it to a driver process's in-flight cap (obench.backends.pool)."""

    def __init__(self, endpoint: str, region: str, *, session=None, credentials=None, signer=None):
        endpoint = endpoint.rstrip("/")
        self.endpoint = endpoint if endpoint.startswith("http") else "https://" + endpoint
        self.region = region
        self.s = session or pool.session()
        self._creds = credentials
        self._signer = signer  # test hook: callable(method, url, body, headers) -> headers

    def size_pool(self, inflight: int):
        return pool.ensure(self.s, inflight, 1)

    def _sign(self, method, url, body, headers):
        if self._signer is not None:
            return self._signer(method, url, body, headers)
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest
        if self._creds is None:
            self._creds = instance_session_creds()
        req = AWSRequest(method=method, url=url, data=body, headers=headers)
        SigV4Auth(self._creds.get_frozen_credentials(), "es", self.region).add_auth(req)
        return dict(req.headers.items())

    def _encode(self, method: str, path: str, body=None, *, headers=None, ndjson=False) -> tuple:
        url = self.endpoint + _encode_query(path)
        if body is None or isinstance(body, bytes):
            data = body
        elif isinstance(body, str):
            data = body.encode()
        else:
            data = json.dumps(body).encode()
        h = {"Content-Type": "application/x-ndjson" if ndjson else "application/json", "Accept-Encoding": "identity"}
        if headers:
            h.update(headers)
        return url, data, h

    def prepare(self, method: str, path: str, body=None, *, headers=None, ndjson=False):
        """Encoded and signed request, ready to send now (signing is CPU work done before the send clock starts)."""
        url, data, h = self._encode(method, path, body, headers=headers, ndjson=ndjson)
        h = self._sign(method, url, data, h)
        return requests.Request(method, url, data=data, headers=h).prepare()

    def prepare_late(self, method: str, path: str, body=None, *, headers=None, ndjson=False):
        """D-79: encode now, sign later. -> build() -> signed PreparedRequest. The open-loop driver calls build() after
        the request holds its in-flight slot, right before the send clock starts: a SigV4 signature is valid for
        5 minutes, and a request that waits longer than that for a slot (system backpressure) would otherwise be
        rejected with HTTP 403 "Signature expired"."""
        url, data, h = self._encode(method, path, body, headers=headers, ndjson=ndjson)

        def build():
            return requests.Request(method, url, data=data, headers=self._sign(method, url, data, dict(h))).prepare()
        return build

    def send_prepared(self, prep, *, timeout_s: float = 60.0):
        """-> (http status or None, body bytes, t0_ns, t1_ns, error or None); the clock covers send and body read.
        Whether the request opened a connection, and its connect time, are left in pool.last() for this thread."""
        pool.begin()
        t0 = time.monotonic_ns()
        try:
            r = self.s.send(prep, timeout=timeout_s)
            content = r.content
            t1 = time.monotonic_ns()
            pool.end()
            return r.status_code, content, t0, t1, None
        except requests.RequestException as e:
            t1 = time.monotonic_ns()
            pool.end()
            return None, b"", t0, t1, pool.transport_error(e)

    def send(self, method: str, path: str, body=None, *, timeout_s: float = 60.0, headers=None, ndjson=False):
        """-> (http status or None, body bytes, t0_ns, t1_ns, error or None)."""
        return self.send_prepared(self.prepare(method, path, body, headers=headers, ndjson=ndjson),
                                  timeout_s=timeout_s)

    def json(self, method: str, path: str, body=None, *, timeout_s: float = 120.0, ndjson=False):
        """Convenience for control calls: -> (status, parsed body or {"_text": ...})."""
        st, c, _, _, err = self.send(method, path, body, timeout_s=timeout_s, ndjson=ndjson)
        if err:
            return 0, {"error": err}
        try:
            return st, json.loads(c) if c else {}
        except ValueError:
            return st, {"_text": c[:4000].decode("utf-8", "replace")}


def os_http(env: dict) -> OsHttp:
    o = env["os"]
    ep = o.get("endpoint")
    if not ep:
        import boto3
        d = boto3.client("opensearch", region_name=env["region"]).describe_domain(DomainName=o["domain"])
        ep = "https://" + (d["DomainStatus"].get("Endpoints", {}).get("vpc") or d["DomainStatus"]["Endpoint"])
    return OsHttp(ep, env["region"])


def _items(d, prefix=""):
    for k, v in d.items():
        p = f"{prefix}{k}"
        if isinstance(v, dict) and v:
            yield from _items(v, p + ".")
        else:
            yield p, v


def flatten_columns(names: list, rows: list):
    """Expand object-valued columns into dotted columns (`resource` -> `resource.attributes.service.name`)."""
    obj = {}
    for j in range(len(names)):
        keys = []
        for r in rows:
            v = r[j] if j < len(r) else None
            if isinstance(v, dict):
                for k, _ in _items(v):
                    if k not in keys:
                        keys.append(k)
        if keys:
            obj[j] = keys
    if not obj:
        return list(names), rows
    out_names = []
    for j, n in enumerate(names):
        out_names += [f"{n}.{k}" for k in obj[j]] if j in obj else [n]
    out_rows = []
    for r in rows:
        o = []
        for j, v in enumerate(r):
            if j in obj:
                flat = dict(_items(v)) if isinstance(v, dict) else {}
                o += [flat.get(k) for k in obj[j]]
            else:
                o.append(v)
        out_rows.append(o)
    return out_names, out_rows


def _fail(st, content, err, t0, t1):
    nb = len(content)
    if err is not None:
        return Result(status="timeout" if err.startswith("timeout") else "error", t_start_ns=t0, t_end_ns=t1,
                      columns=[], rows=None, n_rows=0, n_bytes=nb, http_status=None, error=err, server_query_id=None)
    msg = content[:4000].decode("utf-8", "replace")
    low = msg.lower()
    status = "rejected" if st == 429 or any(m in low for m in REJECT_MARKERS) else "error"
    return Result(status=status, t_start_ns=t0, t_end_ns=t1, columns=[], rows=None, n_rows=0, n_bytes=nb,
                  http_status=st, error=f"HTTP {st}: {msg[:2000]}", server_query_id=None)


def os_result(st, content, err, t0, t1, capture=True) -> Result:
    """Parse a PPL/SQL response (`schema` + `datarows`)."""
    if err is None and st == 200:
        try:
            j = json.loads(content)
        except ValueError:
            j = None
        if isinstance(j, dict) and "datarows" in j:
            names = [s.get("alias") or s.get("name") for s in j.get("schema", [])]
            names, rows = flatten_columns(names, j["datarows"])
            return Result(status="ok", t_start_ns=t0, t_end_ns=t1, columns=names, rows=rows if capture else None,
                          n_rows=len(rows), n_bytes=len(content), http_status=st, error=None, server_query_id=None)
    return _fail(st, content, err, t0, t1)


def plain_result(st, content, err, t0, t1, column="response") -> Result:
    if err is None and st == 200:
        return Result(status="ok", t_start_ns=t0, t_end_ns=t1, columns=[column],
                      rows=[[content.decode("utf-8", "replace")]], n_rows=1, n_bytes=len(content), http_status=st,
                      error=None, server_query_id=None)
    return _fail(st, content, err, t0, t1)


class PplBackend:
    system = "os"
    lang = "ppl"
    path = "/_plugins/_ppl"
    explain_path = "/_plugins/_ppl/_explain"

    def __init__(self, env: dict, http: OsHttp | None = None):
        self.http = http or os_http(env)

    def execute(self, text: str, *, timeout_s: float, query_id: str, capture: bool = True,
                raw: bool = False) -> Result:
        st, c, t0, t1, err = self.http.send("POST", self.path, {"query": text}, timeout_s=timeout_s,
                                            headers={"X-Opaque-Id": query_id})
        r = os_result(st, c, err, t0, t1, capture)
        if raw:
            r.raw = bytes(c)
        return pool.tag(r)

    def size_pool(self, inflight: int):
        """Keep one pooled connection per in-flight request of this driver process (one endpoint host)."""
        return self.http.size_pool(inflight)

    DRAIN_POOLS = ("search", "sql-worker", "analytics")

    def running(self, prefix: str) -> tuple:
        """D-97 drain signal: (requests of the harness whose X-Opaque-Id starts with `prefix` still running, signal
        name), from `_tasks`. When the domain's tasks carry no X-Opaque-Id at all (the header is not propagated), the
        fallback is the active threads of the search, SQL/PPL and analytics thread pools over all nodes (idle: 0)."""
        st, j = self.http.json("GET", "/_tasks?detailed=true", timeout_s=20)
        if st == 200 and isinstance(j, dict):
            tasks = [t for n in (j.get("nodes") or {}).values() for t in (n.get("tasks") or {}).values()]
            ids = [((t.get("headers") or {}).get("X-Opaque-Id")) for t in tasks]
            if any(ids):
                return sum(1 for x in ids if x and str(x).startswith(prefix)), "os _tasks X-Opaque-Id prefix " + prefix
        st, j = self.http.json("GET", "/_nodes/stats/thread_pool", timeout_s=20)
        if st != 200:
            raise RuntimeError("thread pool stats: HTTP %s" % st)
        act = 0
        for n in ((j or {}).get("nodes") or {}).values():
            for name, v in ((n.get("thread_pool") or {}).items()):
                if any(name.startswith(x) for x in self.DRAIN_POOLS):
                    act += int((v or {}).get("active") or 0)
        return act, "os thread pools active (search, sql-worker, analytics*); tasks had no X-Opaque-Id"

    def prepare(self, text: str, *, timeout_s: float, query_id: str, capture: bool = True):
        """Open-loop drivers: encode now; sign and send later. Returns fire() -> Result (same as execute). fire() signs
        first and then starts the send clock (D-79): the driver calls it once the request holds its in-flight slot,
        so the signature is fresh however long the request waited for the slot, and signing is not timed."""
        build = self.http.prepare_late("POST", self.path, {"query": text}, headers={"X-Opaque-Id": query_id})

        def fire() -> Result:
            st, c, t0, t1, err = self.http.send_prepared(build(), timeout_s=timeout_s)
            return pool.tag(os_result(st, c, err, t0, t1, capture))
        return fire

    def noop(self) -> Result:
        st, c, t0, t1, err = self.http.send("GET", "/", timeout_s=10.0)
        return pool.tag(plain_result(st, c, err, t0, t1))

    def fresh_noop(self) -> Result:
        """TC-CAL-01: the no-op round trip on a new session, so the request opens its own connection (TCP + TLS)."""
        h = OsHttp(self.http.endpoint, self.http.region, session=pool.session(), credentials=self.http._creds,
                   signer=self.http._signer)
        try:
            st, c, t0, t1, err = h.send("GET", "/", timeout_s=10.0)
            return pool.tag(plain_result(st, c, err, t0, t1))
        finally:
            h.s.close()

    def explain(self, text: str) -> Result:
        st, c, t0, t1, err = self.http.send("POST", self.explain_path, {"query": text}, timeout_s=60.0)
        return plain_result(st, c, err, t0, t1, column="plan")


def make(env: dict, system: str, lang: str) -> PplBackend:
    return PplBackend(env)
