# SPDX-License-Identifier: Apache-2.0
"""OpenSearch PPL backend: SigV4-signed HTTPS requests to an Amazon OpenSearch Service domain endpoint, or (D-171) HTTP
Basic authentication to an external OpenSearch domain that is not part of the deployed stack (`os.external`).

Latency is the client round trip: the monotonic clock starts after the request is signed (signing is the same for
every request and is not part of the server's work) and stops after the full response body has been read. Responses
are requested uncompressed (`Accept-Encoding: identity`) so decompression cost does not differ between clients.
"""
from __future__ import annotations

import base64
import json
import os
import re
import stat
import time
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import requests

from . import conninfo, pool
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


def read_basic_auth(path: str) -> tuple:
    """D-171: (user, password) from a JSON file {"user": .., "password": ..} that only its owner can read or write.
    A file with any group or other permission bit set is refused: it may hold the password of a domain that is not
    ours. Neither value is ever logged or written elsewhere."""
    st = os.stat(path)
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise PermissionError("basic auth file %s has mode %o: it must be 600 (owner read/write only)"
                              % (path, stat.S_IMODE(st.st_mode)))
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    if not isinstance(d, dict) or not d.get("user") or not d.get("password"):
        raise ValueError("basic auth file %s: expected a JSON object with user and password" % path)
    return str(d["user"]), str(d["password"])


# D-171: what the harness may change on an external domain: its own indexes (obench-*, and the G-15 indexes
# otel-*-g15-*), bulk requests and PPL and SQL queries (D-175). Every other changing request is refused before it
# is sent (index templates, snapshots, security, aliases, another team's index, a wildcard target), and since D-270 a
# cluster setting too: the benchmark sets none, on any domain.
EXTERNAL_OWN_INDEX = re.compile(r"^(obench-[a-z0-9._-]+|otel-[a-z]+-g15-[0-9]+)$")
# D-175: the SQL endpoints too (TC-VAL's SQL variants, COMPAT's explain of every text): queries, like PPL
EXTERNAL_PATHS = ("/_plugins/_ppl", "/_plugins/_ppl/_explain", "/_plugins/_sql", "/_plugins/_sql/_explain", "/_bulk")


# D-186: cancelling a task of the harness's own request (found by its X-Opaque-Id in `_tasks`), POST only
EXTERNAL_CANCEL = re.compile(r"^/_tasks/[A-Za-z0-9_-]+:[0-9]+/_cancel$")


def external_allowed(method: str, path: str) -> bool:
    if method.upper() in ("GET", "HEAD"):
        return True
    p = urlsplit(path).path.rstrip("/") or "/"
    if p in EXTERNAL_PATHS:
        return method.upper() == "POST"
    if EXTERNAL_CANCEL.match(p):
        return method.upper() == "POST"
    first, _, rest = p.lstrip("/").partition("/")
    names = unquote(first).split(",")
    if not names or not all(EXTERNAL_OWN_INDEX.match(n) for n in names):
        return False
    return rest in ("", "_bulk", "_refresh", "_flush", "_count", "_search", "_settings", "_forcemerge")


class OsHttp:
    """Pooled HTTPS session to one domain endpoint with per-request SigV4 signing (service `es`), or with HTTP Basic
    authentication when `basic_auth_file` is given (D-171, an external domain: the credentials are read from that
    mode-600 file, and only the harness's own indexes may be changed, external_allowed). The pool keeps the default 10
    connections until `size_pool` grows it to a driver process's in-flight cap (obench.backends.pool)."""

    def __init__(self, endpoint: str, region: str, *, session=None, credentials=None, signer=None,
                 basic_auth_file: str | None = None):
        endpoint = endpoint.rstrip("/")
        self.endpoint = endpoint if endpoint.startswith("http") else "https://" + endpoint
        self.region = region
        self.s = session or pool.session()
        self._creds = credentials
        self._signer = signer  # test hook: callable(method, url, body, headers) -> headers
        self.basic_auth_file = basic_auth_file
        self._basic = None
        if basic_auth_file:
            u, pw = read_basic_auth(basic_auth_file)
            self._basic = "Basic " + base64.b64encode(("%s:%s" % (u, pw)).encode()).decode()

    def auth_opts(self) -> dict:
        """What a worker process needs to build the same client: {} for SigV4, else the auth file path (never the
        password)."""
        return {"basic_auth_file": self.basic_auth_file} if self.basic_auth_file else {}

    def size_pool(self, inflight: int):
        return pool.ensure(self.s, inflight, 1)

    def _sign(self, method, url, body, headers):
        if self._basic is not None:
            return dict(headers, Authorization=self._basic)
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
        if self._basic is not None and not external_allowed(method, path):
            raise PermissionError("external OpenSearch domain: refusing %s %s (only the harness's own indexes may "
                                  "change, D-171)" % (method, urlsplit(path).path))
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
        conninfo.begin()                # D-279: this request's connection identity, conninfo.last()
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
        if err:             # D-278: `transport` is what the exception tells (pool.transport_kind)
            return 0, {"error": err, "transport": pool.last_transport()}
        try:
            return st, json.loads(c) if c else {}
        except ValueError:
            return st, {"_text": c[:4000].decode("utf-8", "replace")}


def os_http(env: dict) -> OsHttp:
    """The client of the run's domain. D-171: the authentication follows only `os.external` and `os.auth`: an external
    domain with `auth: basic` uses HTTP Basic from `os.basic_auth_file`, and its endpoint comes from env alone; any
    other env signs with SigV4 as before."""
    o = env["os"]
    if o.get("external"):
        if o.get("auth") != "basic" or not o.get("basic_auth_file"):
            raise ValueError("os.external needs auth: basic and basic_auth_file")
        if not o.get("endpoint"):
            raise ValueError("os.external needs os.endpoint (an external domain is never described)")
        return OsHttp(o["endpoint"], env["region"], basic_auth_file=o["basic_auth_file"])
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

    CANCEL_WAIT_S = 120.0

    def _tasks_of(self, query_id: str):
        """([(task id, task)] whose X-Opaque-Id is `query_id`, HTTP status); the list is None when _tasks did not
        answer 200."""
        st, j = self.http.json("GET", "/_tasks?detailed=true", timeout_s=20)
        if st != 200 or not isinstance(j, dict):
            return None, st
        return [(tid, t) for n in (j.get("nodes") or {}).values() for tid, t in (n.get("tasks") or {}).items()
                if ((t.get("headers") or {}).get("X-Opaque-Id")) == query_id], st

    def cancel(self, query_id: str, wait_s: float | None = None, sleep=time.sleep) -> dict:
        """D-186: stop a request the client gave up on. The tasks that carry its X-Opaque-Id (the harness sends its
        query id there, D-97) are cancelled with `POST _tasks/<task>/_cancel` (each task whose parent is not one of
        them; OpenSearch cancels the children with it), then `_tasks` is read every second until none is left or
        `wait_s` (120 s) passed, so the next execution does not overlap it. -> {how, tasks, cancelled, refused,
        gone_after_s, still_running, outcome}; never raises for an answer the domain gives."""
        wait = self.CANCEL_WAIT_S if wait_s is None else float(wait_s)
        t0 = time.monotonic()
        rec = {"how": "_tasks X-Opaque-Id"}
        tasks, st = self._tasks_of(query_id)
        if tasks is None:
            rec.update(outcome="tasks not readable", http_status=st)
            return rec
        if not tasks:
            rec.update(outcome="no task carries the request id (it had ended)", tasks=0)
            return rec
        ids = {tid for tid, _ in tasks}
        cancelled, refused = 0, []
        for tid, t in tasks:
            if t.get("parent_task_id") in ids:
                continue
            c_st, j = self.http.json("POST", "/_tasks/%s/_cancel" % tid, timeout_s=20)
            fails = (j or {}).get("node_failures") or (j or {}).get("task_failures") if isinstance(j, dict) else None
            if c_st == 200 and not fails:
                cancelled += 1
            else:
                refused.append({"task": tid, "http_status": c_st, "cancellable": t.get("cancellable"),
                                "error": str(fails or (j or {}).get("error") or "")[:200]})
        gone = None
        while True:
            left, _ = self._tasks_of(query_id)
            if left == []:
                gone = round(time.monotonic() - t0, 1)
                break
            if time.monotonic() - t0 >= wait:
                break
            sleep(1.0)
        rec.update(tasks=len(tasks), cancelled=cancelled, refused=refused[:3], gone_after_s=gone,
                   still_running=gone is None,
                   outcome=("gone after %.1f s" % gone) if gone is not None else "still running after %.0f s" % wait)
        return rec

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

    def engine_noop(self) -> Result:
        """TC-CAL-02 (D-181): the query-engine no-op, `SELECT 1` through the SQL plugin on the pooled connection."""
        st, c, t0, t1, err = self.http.send("POST", "/_plugins/_sql", {"query": "SELECT 1"}, timeout_s=10.0)
        return pool.tag(os_result(st, c, err, t0, t1))

    def fresh_noop(self) -> Result:
        """TC-CAL-01: the no-op round trip on a new session, so the request opens its own connection (TCP + TLS)."""
        h = OsHttp(self.http.endpoint, self.http.region, session=pool.session(), credentials=self.http._creds,
                   signer=self.http._signer, basic_auth_file=getattr(self.http, "basic_auth_file", None))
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
