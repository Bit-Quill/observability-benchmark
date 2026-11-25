# SPDX-License-Identifier: Apache-2.0
"""ClickHouse HTTPS backend: password user over TLS (per-run CA), pooled connections, round-robin over the cluster
nodes. The pool keeps the default 10 connections per node until `size_pool` grows it to a driver process's in-flight
cap (obench.backends.pool).

Responses use JSONCompact with unquoted 64-bit integers and no HTTP compression. The client clock covers send and the
full body read; parsing happens after the clock stops. `max_execution_time` is set to the client timeout so a query the
client gave up on does not keep running on the server.
"""
from __future__ import annotations

import itertools
import json
import math
import time

import requests

from . import pool
from .base import Result

TIMEOUT_CODES = {"159", "160", "209", "210"}      # TIMEOUT_EXCEEDED, TOO_SLOW, SOCKET_TIMEOUT, NETWORK_ERROR
REJECT_CODES = {"202"}                             # TOO_MANY_SIMULTANEOUS_QUERIES


class ChHttp:
    def __init__(self, env: dict, *, session=None):
        ch = env["ch"]
        self.region = env.get("region", "us-west-2")
        self.hosts = [h["private_dns"] for h in ch["hosts"]]
        self.port = int(ch.get("https_port", 8443))
        self.user = ch.get("user", "obench")
        self._password = ch.get("password")
        self.secret_arn = ch.get("secret_arn")
        self.cluster = ch.get("cluster", "obench")
        ca = ch.get("ca_file")
        self.verify = ca if ca else True
        self.s = session or pool.session(hosts=len(self.hosts))
        self._rr = itertools.count()

    def size_pool(self, inflight: int):
        """Keep `inflight` pooled connections per node: requests rotate over the nodes, but a slow node can hold
        every request of the process."""
        return pool.ensure(self.s, inflight, len(self.hosts))

    @property
    def password(self) -> str:
        if self._password is None:
            import boto3
            sm = boto3.client("secretsmanager", region_name=self.region)
            self._password = sm.get_secret_value(SecretId=self.secret_arn)["SecretString"].strip()
        return self._password

    def next_host(self) -> str:
        return self.hosts[next(self._rr) % len(self.hosts)]

    def post(self, query: str | None, *, params: dict | None = None, host: str | None = None, data=None,
             timeout_s: float = 60.0):
        """POST the query as the body (or in the URL when `data` carries an insert payload).
        -> (status, content, headers, t0_ns, t1_ns, error)."""
        host = host or self.next_host()
        p = dict(params or {})
        body = data
        if data is None:
            body = query.encode() if isinstance(query, str) else query
        else:
            p["query"] = query
        h = {"X-ClickHouse-User": self.user, "X-ClickHouse-Key": self.password, "Accept-Encoding": "identity"}
        url = f"https://{host}:{self.port}/"
        pool.begin()
        t0 = time.monotonic_ns()
        try:
            r = self.s.post(url, params=p, data=body, headers=h, timeout=timeout_s, verify=self.verify)
            content = r.content
            t1 = time.monotonic_ns()
            pool.end()
            return r.status_code, content, r.headers, t0, t1, None
        except requests.RequestException as e:
            t1 = time.monotonic_ns()
            pool.end()
            return None, b"", {}, t0, t1, pool.transport_error(e)

    def prepare_post(self, query: str, *, params: dict | None = None, host: str | None = None):
        """Encoded query request, ready to send (URL, parameters, headers and body built before the send clock)."""
        host = host or self.next_host()
        h = {"X-ClickHouse-User": self.user, "X-ClickHouse-Key": self.password, "Accept-Encoding": "identity"}
        req = requests.Request("POST", f"https://{host}:{self.port}/", params=dict(params or {}),
                               data=query.encode() if isinstance(query, str) else query, headers=h)
        return self.s.prepare_request(req)

    def send_prepared(self, prep, *, timeout_s: float = 60.0):
        """-> (status, content, headers, t0_ns, t1_ns, error); the clock covers send and body read. Whether the
        request opened a connection, and its connect time, are left in pool.last() for this thread."""
        pool.begin()
        t0 = time.monotonic_ns()
        try:
            r = self.s.send(prep, timeout=timeout_s, verify=self.verify)
            content = r.content
            t1 = time.monotonic_ns()
            pool.end()
            return r.status_code, content, r.headers, t0, t1, None
        except requests.RequestException as e:
            t1 = time.monotonic_ns()
            pool.end()
            return None, b"", {}, t0, t1, pool.transport_error(e)

    def query(self, sql: str, *, host: str | None = None, database: str | None = None, settings: dict | None = None,
              timeout_s: float = 600.0) -> dict:
        """Control/diagnostic query; raises on error. -> {"columns": [...], "rows": [[...]]}."""
        p = {"default_format": "JSONCompact", "output_format_json_quote_64bit_integers": 0, **(settings or {})}
        if database:
            p["database"] = database
        st, c, hdr, _, _, err = self.post(sql, params=p, host=host, timeout_s=timeout_s)
        if err or st != 200:
            raise RuntimeError(f"ClickHouse {host or ''} HTTP {st}: {err or c[:2000].decode('utf-8', 'replace')}")
        if not c.strip():
            return {"columns": [], "rows": []}
        j = json.loads(c)
        return {"columns": [m["name"] for m in j.get("meta", [])], "rows": j.get("data", [])}

    def command(self, sql: str, *, host: str | None = None, settings: dict | None = None, timeout_s: float = 600.0):
        st, c, _, _, _, err = self.post(sql, params=dict(settings or {}), host=host, timeout_s=timeout_s)
        if err or st != 200:
            raise RuntimeError(f"ClickHouse {host or ''} HTTP {st}: {err or c[:2000].decode('utf-8', 'replace')}")
        return c

    def raw(self, sql: str, *, host: str | None = None, timeout_s: float = 600.0) -> bytes:
        """Query whose text carries its own FORMAT clause (e.g. FORMAT Parquet); returns the body bytes."""
        return self.command(sql, host=host, timeout_s=timeout_s)


def ch_result(st, content, headers, t0, t1, err, capture=True) -> Result:
    qid = (headers or {}).get("X-ClickHouse-Query-Id")
    nb = len(content)
    if err is not None:
        return Result(status="timeout" if err.startswith("timeout") else "error", t_start_ns=t0, t_end_ns=t1,
                      columns=[], rows=None, n_rows=0, n_bytes=nb, http_status=None, error=err, server_query_id=qid)
    code = (headers or {}).get("X-ClickHouse-Exception-Code")
    if st == 200 and not code:
        try:
            j = json.loads(content)
            names = [m["name"] for m in j["meta"]]
            rows = j["data"]
            return Result(status="ok", t_start_ns=t0, t_end_ns=t1, columns=names, rows=rows if capture else None,
                          n_rows=len(rows), n_bytes=nb, http_status=st, error=None, server_query_id=qid)
        except (ValueError, KeyError, TypeError):
            msg = content[-2000:].decode("utf-8", "replace")   # exception written after the response started
            code = _code_from_text(msg)
            return Result(status=_status_for(code, msg), t_start_ns=t0, t_end_ns=t1, columns=[], rows=None,
                          n_rows=0, n_bytes=nb, http_status=st, error="stream: " + msg, server_query_id=qid)
    msg = content[:2000].decode("utf-8", "replace")
    return Result(status=_status_for(code, msg), t_start_ns=t0, t_end_ns=t1, columns=[], rows=None, n_rows=0,
                  n_bytes=nb, http_status=st, error=f"HTTP {st} code {code}: {msg}", server_query_id=qid)


def _code_from_text(msg: str):
    i = msg.rfind("Code: ")
    if i < 0:
        return None
    j = i + 6
    k = j
    while k < len(msg) and msg[k].isdigit():
        k += 1
    return msg[j:k] or None


def _status_for(code, msg):
    if code in TIMEOUT_CODES or "TIMEOUT_EXCEEDED" in msg:
        return "timeout"
    if code in REJECT_CODES:
        return "rejected"
    return "error"


class ChBackend:
    system = "ch"
    lang = "chsql"

    def __init__(self, env: dict, http: ChHttp | None = None, database: str | None = None, pin_host: str | None = None):
        self.http = http or ChHttp(env)
        if pin_host:
            self.http.hosts = [pin_host]
        if database is None:
            from ..env import names
            database = names(env)["ch_database"]
        self.database = database
        # per-unit query settings sent with every query of this backend (TC-SER-04: use_query_condition_cache = 0);
        # only settings of the Production tier are allowed (COMPAT G-14 reads their tier from system.settings)
        self.query_settings = dict(env.get("ch_query_settings") or {})

    def _params(self, query_id, timeout_s):
        p = {"database": self.database, "default_format": "JSONCompact",
             "output_format_json_quote_64bit_integers": 0, **self.query_settings}
        if query_id:
            p["query_id"] = query_id
        if timeout_s:
            p["max_execution_time"] = max(1, math.ceil(timeout_s))
        return p

    def execute(self, text: str, *, timeout_s: float, query_id: str, capture: bool = True,
                raw: bool = False) -> Result:
        # built before the clock starts: latency is request start to last byte (test plan, Latency), as on OS-OPT
        prep = self.http.prepare_post(text, params=self._params(query_id, timeout_s))
        st, c, h, t0, t1, err = self.http.send_prepared(prep, timeout_s=timeout_s)
        r = ch_result(st, c, h, t0, t1, err, capture)
        if raw:
            r.raw = bytes(c)
        return pool.tag(r)

    def size_pool(self, inflight: int):
        """Keep one pooled connection per in-flight request of this driver process, per node."""
        return self.http.size_pool(inflight)

    def cancel(self, query_id: str) -> dict:
        """D-186: stop a query the client gave up on with no answer. `max_execution_time` (the client timeout) stops it
        on the server too, but only at the server's next check, so `KILL QUERY ... SYNC` by its query_id is sent to
        every node (requests rotate over the nodes) and returns when it has stopped. -> {how, killed, nodes, errors,
        outcome}."""
        if not query_id or any(c in query_id for c in "'\\"):
            return {"how": "KILL QUERY SYNC by query_id", "outcome": "query id not quotable, not sent"}
        killed, errs = 0, []
        for h in self.http.hosts:
            st, c, hd, t0, t1, err = self.http.post(
                "KILL QUERY WHERE query_id = '%s' SYNC FORMAT JSONCompact" % query_id,
                params=self._params(None, 60), host=h, timeout_s=70.0)
            r = ch_result(st, c, hd, t0, t1, err, True)
            if r.ok:
                killed += len(r.rows or [])
            else:
                errs.append(str(r.error or "")[:160])
        return {"how": "KILL QUERY SYNC by query_id", "killed": killed, "nodes": len(self.http.hosts),
                "errors": errs[:2], "outcome": ("killed %d" % killed) if killed else (
                    "not running (it had stopped)" if not errs else "kill failed on %d node(s)" % len(errs))}

    def running(self, prefix: str) -> tuple:
        """D-97 drain signal: (queries of the harness whose id starts with `prefix` still running on any node,
        signal name). Initial queries only; their shard sub-queries end with them."""
        if not prefix or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_:" for c in prefix):
            raise ValueError("bad query id prefix %r" % prefix)
        cl = self.http.cluster if hasattr(self.http, "cluster") else "obench"
        st, c, h, t0, t1, err = self.http.post(
            "SELECT count() FROM clusterAllReplicas(%s, system.processes) WHERE is_initial_query AND "
            "startsWith(query_id, '%s')" % (cl, prefix), params=self._params(None, 20), timeout_s=20.0)
        r = ch_result(st, c, h, t0, t1, err, True)
        if not r.ok:
            raise RuntimeError(r.error or "system.processes query failed")
        return int(r.rows[0][0]) if r.rows else 0, "ch system.processes (query_id prefix %s)" % prefix

    def prepare(self, text: str, *, timeout_s: float, query_id: str, capture: bool = True):
        """Open-loop drivers: build the request now, send later. Returns fire() -> Result (same as execute)."""
        prep = self.http.prepare_post(text, params=self._params(query_id, timeout_s))

        def fire() -> Result:
            st, c, h, t0, t1, err = self.http.send_prepared(prep, timeout_s=timeout_s)
            return pool.tag(ch_result(st, c, h, t0, t1, err, capture))
        return fire

    def noop(self) -> Result:
        st, c, h, t0, t1, err = self.http.post("SELECT 1", params=self._params(None, 10), timeout_s=10.0)
        return pool.tag(ch_result(st, c, h, t0, t1, err))

    def engine_noop(self) -> Result:
        """TC-CAL-02 (D-181): the query-engine no-op. On ClickHouse it is the front-end no-op, `SELECT 1`: the HTTP
        interface hands every request to the query engine."""
        return self.noop()

    def fresh_noop(self) -> Result:
        """TC-CAL-01: SELECT 1 on a new session, so the request opens its own connection (TCP + TLS). A copy of the
        HTTP client carries the new session: other users of this backend keep the shared pool."""
        import copy
        h = copy.copy(self.http)
        h.s = pool.session(hosts=len(self.http.hosts))
        try:
            st, c, hd, t0, t1, err = h.post("SELECT 1", params=self._params(None, 10), timeout_s=10.0)
            return pool.tag(ch_result(st, c, hd, t0, t1, err))
        finally:
            h.s.close()

    def explain(self, text: str, options: str = "") -> Result:
        """EXPLAIN [options] text: a parse check, or with options="indexes = 1" the index analysis (G-19)."""
        st, c, h, t0, t1, err = self.http.post("EXPLAIN %s%s" % (options + " " if options else "", text),
                                               params=self._params(None, 60), timeout_s=60.0)
        return ch_result(st, c, h, t0, t1, err)


def make(env: dict, system: str, lang: str) -> ChBackend:
    """system ch: the exporter schema's database; cs: the ClickStack schema's (obench.chschema)."""
    if system == "cs":
        from ..env import names
        nm = names(env)
        # D-308: a W2 run's queries read the W2 database (one W2 schema on every ClickHouse system)
        b = ChBackend(env, database=nm["w2_database"] if env.get("workload") == "w2" else nm["cs_database"])
        b.system = "cs"
        return b
    return ChBackend(env)
