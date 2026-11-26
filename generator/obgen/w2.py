# SPDX-License-Identifier: Apache-2.0
"""W2, the second workload: one table of Kubernetes container log lines (27 columns), generated from scratch.

W2 is modelled on the public description of a one-billion-log benchmark of container logs (one wide table, an index
on the message text, skip indexes on three identifier columns, no index on a low-cardinality container column, 19
queries over the whole data range). It shares no code, schema, query text, data or vocabulary with that benchmark:
every name, template and word below is our own (D-348).

Determinism: every value of row i is a pure function of (seed, i) through keyed hashes (obgen.mix), so the bytes of a
file do not depend on the number of workers or on how rows are split into files; files hold rows in ascending time.

The shape of the traffic (D-348):
  bursts     the rows are cut into bursts of BURST consecutive rows (a fraction of a second at tiers S and M); every
             trace lives inside one burst, so its lines are close in time, and its lines are interleaved with the
             lines of the other traces of the burst
  background about BG_SHARE of the rows: lines no request causes (health probes, GC, metrics scrapes, pool stats,
             config reloads, job runs); they carry no trace, span or request id, in the columns or in the text
  traces     the other rows: a trace has a skewed size (mean about 8 lines, a long tail up to TRACE_CAP) and visits
             several services; each visit (a hop) is one pod and has its own span id and request id, shared by the
             hop's lines (about LINES_PER_HOP lines); the first line of a hop is its access line, written by the
             pod's mesh proxy where the app has one; request-scoped lines print the trace, span and request ids as
             whole tokens, the same values as their columns
  apps       ZIPF-skewed: a few apps and, inside an app, a few pods carry most rows; deployment pods restart and get
             new names, stateful pods (`<app>-<n>`) live through the whole range; an app lives in one namespace
  container  a function of the pod and the line: the app's main container (named as the app), its mesh proxy or
             its metrics agent (len(APPS) + 2 values)
  clients    a user belongs to one home client (a NAT or a device; skewed), a client to one client library, which
             gives the TLS fingerprint and the user agent; a session is one visit of a user (30 minutes)
  addresses  only reserved ranges: nodes in 192.0.2.0/24 (RFC 5737), pods in the top /20 of the RFC 2544 benchmark
             block, clients in the rest of that block (D-349)
  messages   our own line shapes of varied length (proxy and server access lines, structured JSON app lines with
             request payloads, handler lines, SQL debug lines, outbound calls, background lines) and multi-line
             stack traces on a share of ERROR and FATAL lines, joined with newlines as a log agent's multiline
             parser does and capped at STACK_CAP bytes; 1% of the lines hold non-ASCII characters

No value is a real account id, host name, internal address or instance id; check_dataset fails on any such value.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
from dataclasses import asdict, dataclass
from multiprocessing import get_context

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from . import __version__
from .mix import derive_key, hex64, hex128, khash, unit_float

NS = 10**9
P = 1000003
SIGNAL = "w2"
WRITER_OPTS = dict(compression="zstd", compression_level=3, use_dictionary=True, write_statistics=True,
                   store_schema=True)
ROW_GROUP = 262144          # rows generated per step (and the data check's batch)
PARQUET_ROW_GROUP = 65536   # rows per Parquet row group: about 85 MB of message text, so a loader process that
                            # decodes one row group at a time stays small with ~1 KB messages (D-348)

W2_SCHEMA = pa.schema([
    ("row_id", pa.uint64()), ("timestamp", pa.timestamp("ns", tz="UTC")), ("level", pa.string()),
    ("message", pa.string()), ("host", pa.string()), ("stream", pa.string()), ("namespace", pa.string()),
    ("pod", pa.string()), ("container", pa.string()), ("node", pa.string()), ("app", pa.string()),
    ("app_version", pa.string()), ("pod_ip", pa.string()), ("trace_id", pa.string()), ("span_id", pa.string()),
    ("request_id", pa.string()), ("http_method", pa.string()), ("http_path", pa.string()),
    ("http_status", pa.uint16()), ("latency_ms", pa.float64()), ("bytes", pa.uint64()), ("client_ip", pa.string()),
    ("tls_fingerprint", pa.string()), ("user_id", pa.string()), ("session_id", pa.string()), ("region", pa.string()),
    ("zone", pa.string()), ("cluster", pa.string())])
COLUMNS = [f.name for f in W2_SCHEMA if f.name != "row_id"]          # the 27 loaded columns

# the traffic model (D-348)
BURST = 256                 # rows per burst; a trace never leaves its burst
BG_SHARE = 0.12             # background lines
TRACE_MU, TRACE_SIGMA, TRACE_CAP = 1.674, 0.9, 128    # trace size: round(lognormal), mean about 8 before the cut
LINES_PER_HOP = 3.0
STACK_CAP = 16384           # bytes of one multi-line entry, as a log agent's multiline limit
CLIENT_SPACE = 126976       # client addresses: the RFC 2544 block without its top /20 (the pods' addresses)
POD_SPACE = 4094


@dataclass
class Tier:
    name: str
    rows: int
    end: str = "2026-01-08T00:00:00Z"   # the W1 window end
    days: int = 7
    rows_per_file: int = 1_000_000
    replica_scale: float = 6.0           # mean replicas per app = replica_scale * 3
    life_factor: float = 4.0             # pod lifetimes = base lifetimes * life_factor
    nodes: int = 48
    clients: int = 0                     # 0: 0.5% of the rows, at most CLIENT_SPACE
    users: int = 1_000_000
    libraries: int = 3000                # client libraries (TLS fingerprint and user agent)


TIERS = {
    "XS": Tier("XS", 1_000_000, rows_per_file=250_000, replica_scale=2.0, life_factor=4.0, nodes=12, users=20_000,
               libraries=600),
    "S": Tier("S", 100_000_000),
    "M": Tier("M", 1_000_000_000, rows_per_file=10_000_000, replica_scale=20.0, life_factor=1.5, nodes=120,
              users=5_000_000),
}

# ------------------------------------------------------------------ vocabulary (ours)
# (app, namespace, language, mesh proxy); the first four are the edge apps every trace enters by
APP_DEFS = [
    ("web-gateway", "edge", "go", True), ("api-gateway", "edge", "go", True), ("mobile-bff", "storefront", "node", True),
    ("partner-api", "partners", "java", True),
    ("orders", "checkout", "java", True), ("cart", "storefront", "node", True), ("catalog", "catalog", "java", True),
    ("search", "catalog", "java", True), ("pricing", "catalog", "go", True), ("inventory", "fulfilment", "java", True),
    ("payments", "payments", "java", True), ("billing", "finance", "java", True), ("auth", "identity", "go", True),
    ("accounts", "identity", "java", True), ("profile", "identity", "python", True),
    ("shipping", "fulfilment", "python", True), ("notify", "messaging", "python", True),
    ("reviews", "storefront", "python", True), ("recommend", "ml", "python", True), ("ledger", "finance", "java", True),
    ("fraud", "risk", "python", True), ("quota", "platform", "go", True), ("geo", "platform", "go", True),
    ("session", "identity", "go", True), ("media", "media", "go", False), ("report", "data", "python", False),
    ("export", "data", "java", False), ("mailer", "messaging", "go", False), ("scheduler", "batch", "java", False),
    ("indexer", "catalog", "java", False), ("feature-flags", "platform", "go", False),
    ("audit-log", "risk", "java", False)]
APPS = [a for a, _, _, _ in APP_DEFS]
APP_PKG = [a.replace("-", "") for a in APPS]
N_EDGE = 4
NAMESPACES = sorted({n for _, n, _, _ in APP_DEFS})
SIDECARS = ["mesh-proxy", "metrics-agent"]
CONTAINERS = APPS + SIDECARS
APP_ZIPF, EDGE_W, SLOT_POW, USER_POW, CLIENT_POW, LIB_POW = 1.1, [0.55, 0.25, 0.12, 0.08], 2.2, 2.0, 2.0, 2.5
REGIONS = ["north-1", "north-2", "east-1", "west-1", "south-1", "central-1"]
CLUSTERS = ["kc-%s-%s" % (r, s) for r in REGIONS for s in ("a", "b")]              # 12 clusters
LIFE_H = [0.5, 1.0, 2.0, 4.0, 8.0, 24.0, 0.0]          # 0.0: a stateful app, its pods never restart
METHODS = ["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD"]
METHOD_W = [0.66, 0.20, 0.06, 0.03, 0.03, 0.02]
RESOURCES = ["orders", "carts", "users", "items", "invoices", "sessions", "tokens", "files", "reports", "events",
             "accounts", "prices", "stock", "reviews", "routes", "labels", "groups", "rules", "alerts", "jobs",
             "images", "videos", "notes", "tags", "teams", "plans", "quotes", "refunds", "returns", "coupons"]
STATUSES = [200, 201, 204, 301, 304, 400, 401, 403, 404, 409, 429, 500, 502, 503, 504]
STATUS_W = [0.80, 0.03, 0.02, 0.005, 0.035, 0.02, 0.01, 0.005, 0.03, 0.005, 0.005, 0.01, 0.008, 0.009, 0.008]
LEVELS = ["TRACE", "DEBUG", "INFO", "WARN", "ERROR", "FATAL"]
EVENTS = ["order created", "cart updated", "payment authorized", "price computed", "stock reserved",
          "token issued", "profile loaded", "search executed", "invoice rendered", "shipment scheduled",
          "notification queued", "review stored", "recommendations ranked", "ledger entry posted",
          "risk score computed", "quota checked", "session refreshed", "coupon applied", "refund requested",
          "address validated"]
SQL = [
    "SELECT o.id, o.status, o.total, o.currency, o.created_at FROM orders o WHERE o.customer_id = $1 AND o.created_at"
    " > $2 ORDER BY o.created_at DESC LIMIT 50",
    "SELECT i.sku, i.qty, i.unit_price FROM order_items i JOIN orders o ON o.id = i.order_id WHERE o.id = $1",
    "UPDATE stock SET reserved = reserved + $1, updated_at = now() WHERE sku = $2 AND warehouse = $3 AND available"
    " >= $1",
    "INSERT INTO ledger_entries (account_id, amount, currency, ref, posted_at) VALUES ($1, $2, $3, $4, now())",
    "SELECT p.id, p.name, p.brand, p.category_id, pr.amount FROM products p LEFT JOIN prices pr ON pr.product_id ="
    " p.id AND pr.region = $1 WHERE p.id = ANY($2)",
    "SELECT count(*) FROM sessions WHERE user_id = $1 AND expires_at > now()",
    "DELETE FROM cart_items WHERE cart_id = $1 AND sku = $2",
    "SELECT r.id, r.rating, r.title, r.body, r.created_at FROM reviews r WHERE r.product_id = $1 AND r.state ="
    " 'published' ORDER BY r.helpful DESC, r.created_at DESC LIMIT 20 OFFSET $2",
    "WITH recent AS (SELECT user_id, max(created_at) AS t FROM events WHERE kind = $1 GROUP BY user_id) SELECT"
    " u.id, u.tier FROM users u JOIN recent ON recent.user_id = u.id WHERE recent.t > $2",
    "UPDATE invoices SET state = 'sent', sent_at = now() WHERE id = $1 AND state = 'draft' RETURNING id, number"]
DEPS = ["pg-main", "pg-replica", "kv-store", "queue-bus", "blob-store", "search-node", "mail-relay", "ledger-db"]
JOBS = ["reindex-products", "expire-sessions", "send-digests", "reconcile-ledger", "rotate-keys", "compact-events",
        "refresh-prices", "export-orders", "purge-carts", "rebuild-recommendations"]
CONFIG_KEYS = ["timeouts.read", "timeouts.write", "pool.max_size", "pool.idle", "retry.max_attempts", "retry.backoff",
               "cache.ttl", "cache.size", "features.new_checkout", "features.dark_mode", "limits.rps", "log.level",
               "tracing.sample_rate", "db.statement_timeout", "queue.prefetch", "tls.min_version"]
UA_FORMS = ["Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/%d.0.%d.0 Safari/537.36",
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/%d.%d"
            " Safari/605.1.15",
            "Mozilla/5.0 (iPhone; CPU iPhone OS %d_%d like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile",
            "shopapp-android/%d.%d (okhttp)", "shopapp-ios/%d.%d (CFNetwork)", "partner-sdk-java/%d.%d",
            "python-requests/2.%d.%d", "Go-http-client/1.1 svc-probe/%d.%d", "curl/8.%d.%d",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:%d.0) Gecko/20100101 Firefox/%d.0"]
NONASCII = [" note=\"d\u00e9lai 12 \u00b5s \u2192 retry\"", " item=\"Caf\u00e9 cr\u00e8me 250 g\"",
            " label=\"\u51e6\u7406\u5b8c\u4e86\"", " city=\"M\u00fcnchen\""]
COMMON_TOKENS = ["id", "request", "trace", "span", "user", "ms", "status", "http"]
NODE_NET = (192, 0, 2)                                         # RFC 5737
BENCH_NET = (198, 18)                                          # RFC 2544: the first two octets of the /15 block


def _cum(w):
    c = np.cumsum(np.asarray(w, dtype=np.float64))
    return c / c[-1]


def _pick(u, w):
    return np.searchsorted(_cum(w), u, side="right").clip(0, len(w) - 1)


def _b36(h, n):
    """uint64 -> n base-36 lowercase characters (pyarrow string array)."""
    alpha = np.frombuffer(b"0123456789abcdefghijklmnopqrstuvwxyz", dtype=np.uint8)
    h = np.asarray(h, dtype=np.uint64).copy()
    out = np.empty((len(h), n), dtype=np.uint8)
    for k in range(n):
        out[:, k] = alpha[(h % np.uint64(36)).astype(np.int64)]
        h //= np.uint64(36)
    offs = np.arange(0, n * len(h) + 1, n, dtype=np.int32)
    return pa.StringArray.from_buffers(len(h), pa.py_buffer(offs.tobytes()), pa.py_buffer(out.tobytes()))


def split_by_non_alpha(s: str) -> list:
    """The tokens ClickHouse `tokens(lower(s), 'splitByNonAlpha')` gives: ASCII letters lowered, then maximal runs of
    bytes that are ASCII letters or digits or any byte >= 0x80 (every non-ASCII byte is a token byte)."""
    b = bytes(c ^ 32 if 65 <= c <= 90 else c for c in s.encode("utf-8"))
    return [t.decode("utf-8", "replace") for t in re.findall(rb"[0-9a-z\x80-\xff]+", b)]


def _s(x):
    return pa.array(np.asarray(x).astype(np.int64)).cast(pa.string())


def _take(vocab, idx):
    return pa.array(vocab).take(pa.array(np.asarray(idx, np.int64) % len(vocab)))


def J(*parts):
    """Element-wise concatenation of string arrays and literal strings."""
    return pc.binary_join_element_wise(*[pa.scalar(p) if isinstance(p, str) else p for p in parts], "")


def _ipv4(a, b, c, d):
    return J(_s(a), ".", _s(b), ".", _s(c), ".", _s(d))


def _lognorm(k1, k2, x, mu, sigma):
    u1 = np.maximum(unit_float(khash(k1, x)), 1e-12)
    u2 = unit_float(khash(k2, x))
    return np.exp(mu + sigma * np.sqrt(-2.0 * np.log(u1)) * np.cos(2 * np.pi * u2))


# ------------------------------------------------------------------ stack traces (ours), built once per plan
_JAVA_LAYERS = ["api", "service", "repo", "client", "domain", "config"]
_JAVA_VERBS = ["load", "save", "find", "handle", "apply", "resolve", "validate", "publish", "fetch", "map"]
_EXC = {"java": ["java.net.SocketTimeoutException: Read timed out", "java.lang.IllegalStateException: pool exhausted",
                 "org.example.db.QueryTimeoutException: canceling statement due to statement timeout",
                 "java.lang.NullPointerException: Cannot invoke \"Item.price()\" because \"item\" is null",
                 "java.util.concurrent.TimeoutException: upstream did not answer within 2000 ms"],
        "python": ["TimeoutError: timed out after 5.0 seconds", "KeyError: 'shipping_address'",
                   "ConnectionResetError: [Errno 104] Connection reset by peer",
                   "ValueError: invalid literal for int() with base 10: 'n/a'"],
        "go": ["context deadline exceeded", "dial tcp: i/o timeout", "invalid memory address or nil pointer dereference",
               "write: broken pipe"],
        "node": ["Error: socket hang up", "TypeError: Cannot read properties of undefined (reading 'id')",
                 "Error: connect ETIMEDOUT"]}


def _stack(app: str, lang: str, h: int) -> str:
    """One multi-line stack trace of `app` (deterministic in h), capped at STACK_CAP bytes."""
    r = np.random.default_rng(h)
    cls = "".join(w.capitalize() for w in app.split("-"))
    depth = int(min(120, max(6, round(math.exp(3.0 + 0.6 * r.standard_normal())))))
    ex = _EXC[lang][int(r.integers(len(_EXC[lang])))]
    out = []
    if lang == "java":
        pkg = "org.example.%s" % app.replace("-", "")
        out.append(ex)
        for i in range(depth):
            ly = _JAVA_LAYERS[int(r.integers(len(_JAVA_LAYERS)))]
            vb = _JAVA_VERBS[int(r.integers(len(_JAVA_VERBS)))]
            if i < depth * 0.6:
                out.append("\tat %s.%s.%s%s.%s(%s%s.java:%d)" % (pkg, ly, cls, ly.capitalize(), vb, cls,
                                                                ly.capitalize(), int(r.integers(20, 900))))
            else:
                fw = ["org.example.web.Dispatcher.dispatch(Dispatcher.java:%d)",
                      "org.example.web.FilterChain.next(FilterChain.java:%d)",
                      "java.base/java.util.concurrent.ThreadPoolExecutor.runWorker(ThreadPoolExecutor.java:%d)",
                      "java.base/java.lang.Thread.run(Thread.java:%d)"][int(r.integers(4))]
                out.append("\tat " + fw % int(r.integers(40, 1600)))
        if r.random() < 0.45:
            out.append("Caused by: " + _EXC["java"][int(r.integers(len(_EXC["java"])))])
            for i in range(int(r.integers(3, 12))):
                out.append("\tat org.example.db.Pool.acquire(Pool.java:%d)" % int(r.integers(50, 400)))
            out.append("\t... %d more" % int(r.integers(10, 60)))
    elif lang == "python":
        out.append("Traceback (most recent call last):")
        for i in range(max(3, depth // 3)):
            mod = _JAVA_LAYERS[int(r.integers(len(_JAVA_LAYERS)))]
            vb = _JAVA_VERBS[int(r.integers(len(_JAVA_VERBS)))]
            out.append('  File "/app/%s/%s.py", line %d, in %s_%s' % (app.replace("-", "_"), mod,
                                                                    int(r.integers(10, 700)), vb, mod))
            out.append("    result = await self.%s(%s_id, timeout=self.timeout)" % (vb, mod))
        out.append(ex)
    else:
        out.append("panic: %s" % ex if lang == "go" else ex)
        if lang == "go":
            out.append("")
            out.append("goroutine %d [running]:" % int(r.integers(1, 9000)))
        for i in range(max(4, depth // 2)):
            vb = _JAVA_VERBS[int(r.integers(len(_JAVA_VERBS)))]
            if lang == "go":
                out.append("example.org/%s/internal/%s.(*%s).%s(0xc000%06x)" % (
                    app, _JAVA_LAYERS[int(r.integers(len(_JAVA_LAYERS)))], cls, vb.capitalize(),
                    int(r.integers(0, 1 << 24))))
                out.append("\t/src/%s/internal/%s.go:%d +0x%x" % (app, vb, int(r.integers(10, 900)),
                                                                   int(r.integers(16, 4096))))
            else:
                out.append("    at %s%s (/srv/%s/dist/%s.js:%d:%d)" % (vb, cls, app, vb, int(r.integers(10, 900)),
                                                                     int(r.integers(1, 80))))
    s = "\n".join(out)
    if len(s.encode()) > STACK_CAP:
        s = s.encode()[:STACK_CAP].decode("utf-8", "ignore")
    return s


# ------------------------------------------------------------------ the plan of a tier (pure functions of seed)
class Plan:
    def __init__(self, tier: Tier, seed: int):
        self.tier, self.seed = tier, seed
        import datetime as dt
        end = dt.datetime.strptime(tier.end, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        self.end_ns = int(end.timestamp()) * NS
        self.start_ns = self.end_ns - tier.days * 86400 * NS
        self.clients = tier.clients or int(min(CLIENT_SPACE, max(1000, round(0.005 * tier.rows))))
        self.K = {k: derive_key(seed, "w2:" + k) for k in (
            "bg", "slot", "tsz1", "tsz2", "edge", "svc", "bgapp", "pslot", "phase", "repl", "life", "relph", "relint",
            "th", "tl", "span", "req", "rq2", "meth", "path", "pid", "stat", "lat1", "lat2", "byte1", "byte2", "user",
            "client", "lib", "tls", "kind", "bgkind", "n1", "n2", "n3", "n4", "items", "na", "node", "ip", "rs",
            "pod", "stk", "sess", "uphase", "err", "flag")}
        na = len(APPS)
        ua = unit_float(khash(self.K["repl"], np.arange(na, dtype=np.uint64)))
        self.replicas = np.maximum(1, np.round(tier.replica_scale * (1 + 4 * ua))).astype(np.int64)
        li = (khash(self.K["life"], np.arange(na, dtype=np.uint64)) % np.uint64(len(LIFE_H))).astype(np.int64)
        self.life_s = np.array([LIFE_H[i] * tier.life_factor * 3600 for i in li])          # 0: stateful
        # app weights: Zipf over a seeded order of the services; the edge apps are entered by every trace
        order = np.argsort(khash(self.K["svc"], np.arange(N_EDGE, na, dtype=np.uint64)))
        self.svc_apps = (np.arange(N_EDGE, na)[order]).astype(np.int64)
        self.svc_w = 1.0 / np.power(np.arange(1, na - N_EDGE + 1), APP_ZIPF)
        order2 = np.argsort(khash(self.K["bgapp"], np.arange(na, dtype=np.uint64)))
        self.bg_apps = order2.astype(np.int64)
        self.bg_w = 1.0 / np.power(np.arange(1, na + 1), APP_ZIPF)
        self.lang = [lg for _, _, lg, _ in APP_DEFS]
        self.mesh = np.array([m for _, _, _, m in APP_DEFS])
        self.ns_of = np.array([NAMESPACES.index(n) for _, n, _, _ in APP_DEFS])
        self.rel_int = np.array([86400.0 * (1, 2, 3, 7)[int(x)] for x in
                                 khash(self.K["relint"], np.arange(na, dtype=np.uint64)) % np.uint64(4)])
        self.rel_ph = unit_float(khash(self.K["relph"], np.arange(na, dtype=np.uint64))) * self.rel_int
        # 16 stack traces per app (a failing code path repeats its trace)
        self.stacks = pa.array([_stack(APPS[a], self.lang[a], int(khash(self.K["stk"], np.array([a * 16 + k],
                                np.uint64))[0])) for a in range(na) for k in range(16)])
        mins = tier.days * 1440
        t = (np.arange(mins + 1) * 60.0)
        rate = 1.0 + 0.35 * np.sin(2 * np.pi * (t / 3600.0 - 8.0) / 24.0)
        cdf = np.concatenate([[0.0], np.cumsum((rate[:-1] + rate[1:]) / 2.0)])
        self._grid_t, self._grid_c = t, cdf / cdf[-1]
        self.ua = pa.array([UA_FORMS[x % len(UA_FORMS)] % ((12 + (x // len(UA_FORMS)) % 120, x % 10)[
            :UA_FORMS[x % len(UA_FORMS)].count("%d")]) for x in range(tier.libraries)], pa.string())
        self.node_names = ["%s-n%03d" % (CLUSTERS[k % len(CLUSTERS)][3:], k) for k in range(tier.nodes)]

    # -- time: the inverse of a day/night rate curve on a one-minute grid (monotone in the row index)
    def times(self, rid):
        q = (rid.astype(np.float64) + 0.5) / self.tier.rows
        off = np.interp(q, self._grid_c, self._grid_t) * NS
        return self.start_ns + off.astype(np.int64)

    # -- the burst layout: which rows are background, which trace and hop each other row belongs to
    def layout(self, rid):
        K = self.K
        B = np.uint64(BURST)
        blk = rid // B
        b0, b1 = int(blk.min()), int(blk.max()) + 1
        nb = b1 - b0
        allr = (np.arange(b0, b1, dtype=np.uint64)[:, None] * B + np.arange(BURST, dtype=np.uint64)[None, :]).ravel()
        # rows past the end of the tier (the last burst may be partial) take no trace slot
        isbg = ((unit_float(khash(K["bg"], allr)) < BG_SHARE) | (allr >= np.uint64(self.tier.rows))).reshape(nb, BURST)
        hs = khash(K["slot"], allr).reshape(nb, BURST)
        order = np.argsort(np.where(isbg, np.uint64(2**64 - 1), hs), axis=1, kind="stable")
        slot_of = np.empty_like(order)
        np.put_along_axis(slot_of, order, np.broadcast_to(np.arange(BURST), (nb, BURST)).copy(), axis=1)
        ntr = (~isbg).sum(axis=1)
        size = np.clip(np.round(_lognorm(K["tsz1"], K["tsz2"], allr, TRACE_MU, TRACE_SIGMA)), 1, TRACE_CAP
                       ).astype(np.int64).reshape(nb, BURST)
        cs = np.cumsum(size, axis=1)
        step = BURST * TRACE_CAP + 1
        off = (np.arange(nb, dtype=np.int64) * step)[:, None]
        q = (np.broadcast_to(np.arange(BURST), (nb, BURST)) + off).ravel()
        tix = (np.searchsorted((cs + off).ravel(), q, side="right") - np.repeat(np.arange(nb) * BURST, BURST)
               ).reshape(nb, BURST)
        start = cs - size
        # per row of [rid]
        r = (blk - np.uint64(b0)).astype(np.int64)
        p = (rid % B).astype(np.int64)
        s = slot_of[r, p]
        t = tix[r, s]
        st = start[r, t]
        k = np.minimum(size[r, t], ntr[r] - st)
        j = s - st
        bg = isbg[r, p]
        k = np.where(bg, 1, np.maximum(k, 1))
        j = np.where(bg, 0, j)
        nh = np.maximum(1, np.round(k / LINES_PER_HOP)).astype(np.int64)
        hop = (j * nh) // k
        h0 = (hop * k + nh - 1) // nh
        h1 = ((hop + 1) * k + nh - 1) // nh
        tkey = blk * B + t.astype(np.uint64)
        return {"bg": bg, "tkey": tkey, "hkey": tkey * np.uint64(64) + np.minimum(hop, 63).astype(np.uint64),
                "hop": hop, "j": j, "jh": j - h0, "hlen": h1 - h0, "tsize": k}

    def pod_names(self, podkey):
        """Pod name of each pod key: `<app>-<n>` for a stateful app, else `<app>-<10 chars>-<5 chars>`."""
        uk, inv = np.unique(podkey, return_inverse=True)
        app = (uk >> 40).astype(np.int64)
        slot = ((uk >> 24) & 0xFFFF).astype(np.int64)
        gen = (uk & 0xFFFFFF).astype(np.int64)
        rs = _b36(khash(self.K["rs"], app, gen), 10).to_pylist()
        sx = _b36(khash(self.K["pod"], app, slot, gen), 5).to_pylist()
        names = ["%s-%d" % (APPS[a], s) if self.life_s[a] == 0 else "%s-%s-%s" % (APPS[a], r, x)
                 for a, s, r, x in zip(app, slot, rs, sx)]
        return uk, inv, names

    def node_of(self, podkey):
        return (khash(self.K["node"], podkey) % np.uint64(self.tier.nodes)).astype(np.int64)

    def table(self, a, b):
        """Rows [a, b) as a dict of pyarrow arrays (W2_SCHEMA order) plus the counters the pools need."""
        K, T = self.K, self.tier
        rid = np.arange(a, b, dtype=np.uint64)
        n = len(rid)
        ts = self.times(rid)
        tsec = (ts - self.start_ns) / NS
        L = self.layout(rid)
        bg, tkey, hkey, jh, hlen = L["bg"], L["tkey"], L["hkey"], L["jh"], L["hlen"]
        # the app of each row: the hop's app (hop 0 an edge app), or a background app
        edge = _pick(unit_float(khash(K["edge"], tkey)), EDGE_W)
        svc = self.svc_apps[_pick(unit_float(khash(K["svc"], hkey)), self.svc_w)]
        app = np.where(bg, self.bg_apps[_pick(unit_float(khash(K["bgapp"], rid)), self.bg_w)],
                       np.where(L["hop"] == 0, edge, svc)).astype(np.int64)
        # the pod: a hot few slots of the app (power law), restarts by lifetime
        ukey = np.where(bg, rid, hkey)
        slot = np.minimum((self.replicas[app] * unit_float(khash(K["pslot"], ukey)) ** SLOT_POW).astype(np.int64),
                          self.replicas[app] - 1)
        life = self.life_s[app]
        phase = unit_float(khash(K["phase"], app, slot)) * np.where(life > 0, life, 1.0)
        gen = np.where(life > 0, np.floor((tsec + phase) / np.where(life > 0, life, 1.0)), 0).astype(np.int64)
        podkey = (app << 40) | (slot << 24) | gen
        uk, inv, pnames = self.pod_names(podkey)
        pod = pa.array(pnames, pa.string()).take(pa.array(inv))
        node_i = self.node_of(uk)[inv]
        node = _take(self.node_names, node_i)
        host = pa.array(["%s.%s.k8s.example" % (self.node_names[k], CLUSTERS[k % len(CLUSTERS)])
                         for k in range(T.nodes)]).take(pa.array(node_i))
        cluster = pa.array(CLUSTERS).take(pa.array(node_i % len(CLUSTERS)))
        region = pa.array([CLUSTERS[k % len(CLUSTERS)][3:-2] for k in range(T.nodes)]).take(pa.array(node_i))
        zone = pa.array(["%s-%s" % (CLUSTERS[k % len(CLUSTERS)][3:-2], "abc"[(k // len(CLUSTERS)) % 3])
                         for k in range(T.nodes)]).take(pa.array(node_i))
        node_ip = _ipv4(np.full(n, NODE_NET[0]), np.full(n, NODE_NET[1]), np.full(n, NODE_NET[2]), node_i + 1)
        ipn = (khash(K["ip"], uk) % np.uint64(POD_SPACE)).astype(np.int64)[inv] + 1
        pod_ip = _ipv4(np.full(n, BENCH_NET[0]), np.full(n, BENCH_NET[1] + 1), 240 + (ipn >> 8), ipn & 255)
        rel = np.floor((tsec + self.rel_ph[app]) / self.rel_int[app]).astype(np.int64)
        ver = J("v", _s(1 + app % 4), ".", _s((app * 7 + rel) % 23), ".", _s(rel % 10))
        appname = pa.array(APPS).take(pa.array(app))
        ns = pa.array(NAMESPACES).take(pa.array(self.ns_of[app]))
        # ids: a trace id per trace, a span id and a request id per hop; none on background lines
        empty = pa.array([""] * n, pa.string())
        mbg = pa.array(bg)
        trace_id = pc.if_else(mbg, empty, hex128(khash(K["th"], tkey), khash(K["tl"], tkey)))
        span_id = pc.if_else(mbg, empty, hex64(khash(K["span"], hkey)))
        request_id = pc.if_else(mbg, empty, pc.utf8_slice_codeunits(hex128(khash(K["req"], hkey),
                                                                          khash(K["rq2"], hkey)), 0, 24))
        # the request of the hop
        meth_i = _pick(unit_float(khash(K["meth"], hkey)), METHOD_W)
        res_i = (khash(K["path"], hkey) % np.uint64(len(RESOURCES))).astype(np.int64)
        pid = (khash(K["pid"], hkey) % np.uint64(900000)).astype(np.int64) + 100000
        path = J("/api/v", _s(1 + res_i % 2), pa.array(["/" + x + "/" for x in RESOURCES]).take(pa.array(res_i)),
                 _s(pid))
        status = np.asarray(STATUSES, np.int64)[_pick(unit_float(khash(K["stat"], hkey)), STATUS_W)]
        lat = np.round(_lognorm(K["lat1"], K["lat2"], hkey, 3.0, 1.0), 3)
        nbytes = _lognorm(K["byte1"], K["byte2"], hkey, 7.0, 1.5).astype(np.uint64)
        # the client of the trace: user -> home client -> client library
        uid = np.minimum((T.users * unit_float(khash(K["user"], tkey)) ** USER_POW).astype(np.int64), T.users - 1)
        cli = np.minimum((self.clients * unit_float(khash(K["client"], uid)) ** CLIENT_POW).astype(np.int64),
                         self.clients - 1)
        lib = np.minimum((T.libraries * unit_float(khash(K["lib"], cli)) ** LIB_POW).astype(np.int64),
                         T.libraries - 1)
        client_ip = _ipv4(np.full(n, BENCH_NET[0]), BENCH_NET[1] + (cli >> 16), (cli >> 8) & 255, cli & 255)
        ua = self._agents(lib)
        tls = hex128(khash(K["tls"], lib), khash(K["tls"], lib + 7919))
        user = J("u", pa.array(np.char.zfill(uid.astype(str), 8)))
        uph = unit_float(khash(K["uphase"], uid)) * 1800.0
        sess = hex64(khash(K["sess"], uid, np.floor((tsec + uph) / 1800.0).astype(np.int64)))
        # line kinds and levels
        u_kind = unit_float(khash(K["kind"], rid))
        u_bgk = unit_float(khash(K["bgkind"], rid))
        n1 = (khash(K["n1"], rid) % np.uint64(100000)).astype(np.int64)
        n2 = (khash(K["n2"], rid) % np.uint64(1000)).astype(np.int64)
        n3 = (khash(K["n3"], rid) % np.uint64(64)).astype(np.int64)
        n4 = (khash(K["n4"], hkey) % np.uint64(1000)).astype(np.int64)
        last = (jh == hlen - 1) & (hlen > 1)
        kind = np.full(n, "json", dtype=object)
        kind[(jh == 0) & self.mesh[app]] = "proxy"
        kind[(jh == 0) & ~self.mesh[app]] = "access"
        mid = jh > 0
        kind[mid & (u_kind >= 0.65) & (u_kind < 0.78)] = "handler"
        kind[mid & (u_kind >= 0.78) & (u_kind < 0.91)] = "sql"
        kind[mid & (u_kind >= 0.91)] = "outbound"
        kind[last & (status >= 500)] = "error"
        kind[last & (status >= 400) & (status < 500)] = "reject"
        bgk = np.array(["probe", "gc", "scrape", "pool", "config", "job"], dtype=object)[
            _pick(u_bgk, [0.30, 0.22, 0.15, 0.08, 0.05, 0.20])]
        kind = np.where(bg, bgk, kind)
        u_err = unit_float(khash(K["err"], rid))
        kind[(kind == "job") & (u_err < 0.06)] = "jobfail"
        lvl = np.full(n, 2, np.int64)
        acc = (kind == "proxy") | (kind == "access")
        lvl[acc & (status >= 400)] = 3
        lvl[acc & (status >= 500)] = 4
        lvl[kind == "json"] = np.where(n3[kind == "json"] < 4, 1, 2)
        lvl[(kind == "sql") | (kind == "pool") | (kind == "scrape") | (kind == "probe")] = 1
        lvl[kind == "outbound"] = np.where(n3[kind == "outbound"] < 8, 0, 1)
        lvl[kind == "reject"] = 3
        lvl[(kind == "error") | (kind == "jobfail")] = np.where(n2[(kind == "error") | (kind == "jobfail")] < 30, 5, 4)
        lvl[(kind == "gc") & (n2 >= 900)] = 3
        level = pa.array(LEVELS).take(pa.array(lvl))
        stream = pa.array(["stdout", "stderr"]).take(pa.array((lvl >= 3).astype(np.int64)))
        container = pa.array(CONTAINERS).take(pa.array(np.where(kind == "proxy", len(APPS),
                                                                np.where(kind == "scrape", len(APPS) + 1, app))))
        method = pa.array(METHODS).take(pa.array(meth_i))
        ctx = dict(ts=ts, app=app, appname=appname, ns=ns, ver=ver, lvl=lvl, method=method, path=path, res_i=res_i,
                   pid=pid, status=status, lat=lat, nbytes=nbytes, req=request_id, trace=trace_id, span=span_id,
                   user=user, sess=sess, client_ip=client_ip, ua=ua, pod_ip=pod_ip, node_ip=node_ip, n1=n1, n2=n2,
                   n3=n3, n4=n4, rid=rid, hkey=hkey, pod=pod)
        msg = self._messages(n, kind, ctx)
        na_rows = unit_float(khash(K["na"], rid)) < 0.01
        if na_rows.any():
            frag = _take(NONASCII, n2)
            msg = pc.if_else(pa.array(na_rows), J(msg, frag), msg)
        isreq = ~bg
        mreq = pa.array(isreq)
        zero = np.zeros(n)
        cols = {"row_id": pa.array(rid), "timestamp": pa.array(ts, pa.timestamp("ns", tz="UTC")), "level": level,
                "message": msg, "host": host, "stream": stream, "namespace": ns, "pod": pod, "container": container,
                "node": node, "app": appname, "app_version": ver, "pod_ip": pod_ip, "trace_id": trace_id,
                "span_id": span_id, "request_id": request_id,
                "http_method": pc.if_else(mreq, method, empty), "http_path": pc.if_else(mreq, path, empty),
                "http_status": pa.array(np.where(isreq, status, 0), pa.uint16()),
                "latency_ms": pa.array(np.where(isreq, lat, zero)),
                "bytes": pa.array(np.where(isreq, nbytes, np.uint64(0)).astype(np.uint64)),
                "client_ip": pc.if_else(mreq, client_ip, node_ip),
                "tls_fingerprint": pc.if_else(mreq, tls, empty), "user_id": pc.if_else(mreq, user, empty),
                "session_id": pc.if_else(mreq, sess, empty), "region": region, "zone": zone, "cluster": cluster}
        mlen = pc.binary_length(msg).to_numpy(zero_copy_only=False)
        cnt_cont = np.where(kind == "proxy", len(APPS), np.where(kind == "scrape", len(APPS) + 1, app))
        counts = {
            "pods": dict(zip(uk.tolist(), np.bincount(inv, minlength=len(uk)).tolist())),
            "container": np.bincount(cnt_cont, minlength=len(CONTAINERS)).tolist(),
            "namespace": np.bincount(self.ns_of[app], minlength=len(NAMESPACES)).tolist(),
            "app": np.bincount(app, minlength=len(APPS)).tolist(),
            "level": np.bincount(lvl, minlength=6).tolist(),
            "trace_rows": int(isreq.sum()),
            # each trace and each hop counted once, at its first line, so a file boundary never counts one twice
            "traces": int((isreq & (L["j"] == 0)).sum()),
            "hops": int((isreq & (jh == 0)).sum()),
            "nonascii_rows": int(na_rows.sum()),
            "stack_rows": int((((kind == "error") & (n1 % 100 < 75)) | (kind == "jobfail")).sum()),
            "msg_hist": np.bincount(np.minimum(mlen // 16, 2047), minlength=2048).tolist(),
            "msg_max": int(mlen.max()) if n else 0,
        }
        return cols, counts

    def _agents(self, lib):
        return self.ua.take(pa.array(lib))

    def _messages(self, n, kind, c):
        """The message of each row, by its line kind (all shapes and words are ours)."""
        lvlw = pa.array(LEVELS)
        lvll = pa.array([x.lower() for x in LEVELS])
        out_parts, order = [], []
        iso_s = pc.strftime(pa.array(c["ts"] // NS, pa.timestamp("s", tz="UTC")), format="%Y-%m-%dT%H:%M:%S")
        ms = pc.utf8_lpad(_s((c["ts"] // 10**6) % 1000), 3, "0")
        for name in ("proxy", "access", "json", "handler", "sql", "outbound", "reject", "error", "probe", "gc",
                     "scrape", "pool", "config", "job", "jobfail"):
            m = np.flatnonzero(kind == name)
            if not len(m):
                continue
            mi = pa.array(m)

            def g(col):
                return c[col].take(mi)
            n1, n2, n3, n4 = c["n1"][m], c["n2"][m], c["n3"][m], c["n4"][m]
            app = c["app"][m]
            iso = J(iso_s.take(mi), ".", ms.take(mi), "Z")
            L, Ll = lvlw.take(pa.array(c["lvl"][m])), lvll.take(pa.array(c["lvl"][m]))
            st, lat, nb = c["status"][m], c["lat"][m], c["nbytes"][m]
            ids = J(" request_id=", g("req"), " trace_id=", g("trace"), " span_id=", g("span"))
            logger = J("org.example.", _take(APP_PKG, app), ".", _take(_JAVA_LAYERS, n3), ".",
                       _take(["Controller", "Service", "Repository", "Client", "Handler"], n2))
            thread = J(_take(["http-exec-", "worker-", "io-", "grpc-default-executor-"], n3), _s(n2 % 64))
            if name == "proxy":
                arr = J("[", iso, "] \"", g("method"), " ", g("path"), _take(["", "?expand=items", "?page=2&size=50",
                        "?fields=id,status,total", "?locale=en_GB"], n2), " HTTP/", _take(["1.1", "2"], n3), "\" ",
                        _s(st), " ", _take(["-", "-", "-", "UF", "URX", "DC"], np.where(st >= 500, n3, 0)),
                        " via_upstream - \"-\" ", _s(n1 % 4000), " ", pa.array(nb.astype(str)), " ",
                        _s(np.round(lat)), " ", _s(np.round(lat * 0.9)), " \"", g("client_ip"), "\" \"", g("ua"),
                        "\" \"", g("req"), "\" \"", g("appname"), ".", g("ns"), ".svc.cluster.example:8080\" \"",
                        g("pod_ip"), ":8080\" inbound|8080||", g("appname"), ".", g("ns"),
                        ".svc.cluster.example ", g("pod_ip"), ":", _s(30000 + n1 % 30000), " ", g("pod_ip"),
                        ":8080 ", g("client_ip"), ":", _s(1024 + n2 * 37), " outbound_.8080_._.", g("appname"),
                        " default tls=", _take(["TLSv1.3", "TLSv1.2"], n3 % 5 // 4),
                        " cipher=", _take(["TLS_AES_128_GCM_SHA256", "TLS_AES_256_GCM_SHA384",
                                           "ECDHE-RSA-AES128-GCM-SHA256"], n3),
                        " traceparent=00-", g("trace"), "-", g("span"), "-01 x_request_id=", g("req"),
                        " user=", g("user"))
            elif name == "access":
                arr = J(g("client_ip"), " - ", g("user"), " [", iso, "] \"", g("method"), " ", g("path"),
                        " HTTP/1.1\" ", _s(st), " ", pa.array(nb.astype(str)), " \"https://shop.example/",
                        _take(RESOURCES, n2), "\" \"", g("ua"), "\" rt=", _s(lat // 1000), ".",
                        pc.utf8_lpad(_s(np.round(lat) % 1000), 3, "0"), " upstream=", g("pod_ip"), ":8080 host=",
                        g("appname"), ".", g("ns"), ".svc.cluster.example", ids, " session=", g("sess"))
            elif name in ("json", "reject"):
                k_items = np.minimum((np.round(_lognorm(self.K["items"], self.K["n4"], c["rid"][m],
                                                        2.3, 0.9))).astype(np.int64), 20)
                items = []
                for q in range(20):
                    it = J(",{\"sku\":\"SKU-", _s(100000 + (n1 * 13 + q * 7919) % 900000), "\",\"qty\":",
                           _s(1 + (n2 + q) % 5), ",\"unit_price\":\"", _s(1 + (n1 + q * 31) % 400), ".",
                           pc.utf8_lpad(_s((n2 * 7 + q) % 100), 2, "0"), "\",\"currency\":\"",
                           _take(["EUR", "GBP", "USD", "SEK", "PLN"], n3 + q), "\",\"warehouse\":\"",
                           _take(["wh-north", "wh-east", "wh-central", "wh-south"], n2 + q), "\",\"tags\":[\"",
                           _take(["gift", "sale", "new", "bundle", "fragile", "bulk"], n1 + q), "\"]}")
                    items.append(pc.if_else(pa.array(k_items > q), it, pa.scalar("")))
                item_s = pc.utf8_slice_codeunits(J(*items), 1, 1000000)
                msg_txt = pc.if_else(pa.array(np.full(len(m), name == "reject")),
                                     J("request rejected: ", _take(["validation failed for field 'quantity'",
                                                                    "missing required header 'idempotency-key'",
                                                                    "rate limit exceeded for user", "token expired",
                                                                    "resource not found"], n2)),
                                     _take(EVENTS, app * 3 + n3))
                empty = pa.scalar("")
                headers = pc.if_else(pa.array(n1 % 10 < 7), J(
                    ",\"headers\":{\"accept\":\"application/json\",\"accept_language\":\"",
                    _take(["en-GB,en;q=0.9", "de-DE,de;q=0.8,en;q=0.5", "sv-SE,sv;q=0.9", "pl-PL,pl;q=0.9,en;q=0.4",
                           "en-US,en;q=0.9"], n3), "\",\"x_forwarded_for\":\"", g("client_ip"), "\",\"x_request_id\":\"",
                    g("req"), "\",\"content_type\":\"application/json; charset=utf-8\",\"content_length\":",
                    _s(n1 % 9000), "}"), empty)
                db = pc.if_else(pa.array(n3 % 5 < 3), J(
                    ",\"db\":{\"system\":\"postgresql\",\"statement\":\"", _take(SQL, n3 + app), "\",\"rows\":",
                    _s(n2 % 200), ",\"duration_ms\":", _s(n3 % 40), "}"), empty)
                cache = pc.if_else(pa.array(n2 % 3 == 0), J(
                    ",\"cache\":{\"hit\":", _take(["true", "false"], n3 % 3 // 2), ",\"key\":\"",
                    _take(RESOURCES, n4), ":", _s(c["pid"][m]), "\"}"), empty)
                flags = pc.if_else(pa.array(n4 % 4 == 0), J(
                    ",\"flags\":{\"new_checkout\":", _take(["true", "false"], n4 % 2), ",\"ranking_v2\":",
                    _take(["true", "false"], n4 % 3 // 2), ",\"region_pricing\":", _take(["true", "false"], n4 % 5 // 4),
                    "}"), empty)
                body = pc.if_else(pa.array(k_items > 0), J(",\"items\":[", item_s, "],\"totals\":{\"count\":",
                                                            _s(k_items), ",\"amount\":\"", _s(n1 % 5000), ".",
                                                            pc.utf8_lpad(_s(n2 % 100), 2, "0"), "\"}"), empty)
                arr = J("{\"ts\":\"", iso, "\",\"level\":\"", Ll, "\",\"logger\":\"", logger, "\",\"thread\":\"",
                        thread, "\",\"msg\":\"", msg_txt, "\",\"service\":\"", g("appname"), "\",\"namespace\":\"",
                        g("ns"), "\",\"version\":\"", g("ver"), "\",\"trace_id\":\"", g("trace"), "\",\"span_id\":\"",
                        g("span"), "\",\"request_id\":\"", g("req"), "\",\"user_id\":\"", g("user"),
                        "\",\"session_id\":\"", g("sess"), "\",\"http\":{\"method\":\"", g("method"),
                        "\",\"route\":\"/api/v", _s(1 + c["res_i"][m] % 2), "/", _take(RESOURCES, c["res_i"][m]),
                        "/{id}\",\"status\":", _s(st), ",\"client_ip\":\"", g("client_ip"), "\",\"user_agent\":\"",
                        g("ua"), "\"", headers, "},\"duration_ms\":", _s(n2 % 400), body, db, cache, flags, "}")
            elif name == "handler":
                arr = J(iso_s.take(mi), ".", ms.take(mi), " ", L, " [", thread, "] ", logger, " : completed ",
                        g("method"), " /api/v", _s(1 + c["res_i"][m] % 2), "/", _take(RESOURCES, c["res_i"][m]),
                        "/{id} status=", _s(st), " in ", _s(n2 % 600), " ms user=", g("user"), ids, " db_calls=",
                        _s(n3 % 9), " cache=", _take(["hit", "miss", "stale"], n3), " bytes_out=",
                        pa.array(c["nbytes"][m].astype(str)))
            elif name == "sql":
                arr = J(iso_s.take(mi), ".", ms.take(mi), " ", L, " [db-pool-", _s(n3 % 16), "] ", logger,
                        " : executed query in ", _s(n2 % 90), " ms rows=", _s(n1 % 500), ids, " sql=\"",
                        _take(SQL, n1 + app), "\" params=[", _s(n1), ", '", iso_s.take(mi), "Z']")
            elif name == "outbound":
                arr = J(iso_s.take(mi), ".", ms.take(mi), " ", L, " [", thread, "] ", logger, " : calling ",
                        _take(DEPS, n2), " ", g("method"), " http://", _take(APPS, n1), ".",
                        _take(NAMESPACES, n2), ".svc.cluster.example:8080/internal/", _take(RESOURCES, n3),
                        "/", _s(n1), " attempt=", _s(1 + n3 % 3), " timeout=", _s(500 * (1 + n3 % 4)), "ms", ids)
            elif name == "error":
                stk = self.stacks.take(pa.array(app * 16 + (c["hkey"][m] % np.uint64(16)).astype(np.int64)))
                with_stk = n1 % 100 < 75
                head = J(iso_s.take(mi), ".", ms.take(mi), " ", L, " [", thread, "] ", logger,
                         " : request failed status=", _s(st), " after ", _s(np.round(lat)), " ms user=", g("user"),
                         ids, " cause=\"", _take(["upstream timeout", "dependency unavailable", "unexpected error",
                                                  "database error"], n2), "\"")
                arr = pc.if_else(pa.array(with_stk), J(head, "\n", stk), head)
            elif name == "probe":
                arr = J(iso_s.take(mi), ".", ms.take(mi), " ", L, " [health] ", _take(["readiness", "liveness",
                        "startup"], n3), " probe ok from ", g("node_ip"), " checks=db:ok,cache:ok,queue:",
                        _take(["ok", "ok", "ok", "degraded"], n2), " latency=", _s(n2 % 30), "ms")
            elif name == "gc":
                lg = np.array([self.lang[a] for a in app])
                java = J("[", iso, "][", Ll, "][gc] GC(", _s(n1), ") Pause Young (Normal) (G1 Evacuation Pause) ",
                         _s(200 + n2), "M->", _s(60 + n2 // 4), "M(1024M) ", _s(n2 // 3), ".",
                         pc.utf8_lpad(_s(n1 % 1000), 3, "0"), "ms")
                gol = J("gc ", _s(n1), " @", _s(n1 % 86400), ".", _s(n2), "s ", _s(n3 % 7), "%: 0.0", _s(n3 % 9),
                        "+", _s(n2 % 30), ".", _s(n3 % 10), "+0.0", _s(n2 % 9), " ms clock, ", _s(n2 % 200),
                        "->", _s(n2 % 200 + 4), "->", _s(n2 % 100), " MB, ", _s(n2 % 200 + 5), " MB goal, 8 P")
                oth = J("{\"ts\":\"", iso, "\",\"level\":\"", Ll, "\",\"msg\":\"memory stats\",\"rss_mb\":",
                        _s(100 + n2 % 900), ",\"heap_used_mb\":", _s(50 + n2 % 400), ",\"gc_count\":", _s(n1),
                        ",\"event_loop_lag_ms\":", _s(n3), "}")
                arr = pc.if_else(pa.array(lg == "java"), java, pc.if_else(pa.array(lg == "go"), gol, oth))
            elif name == "scrape":
                arr = J("level=debug ts=", iso, " caller=scrape.go:", _s(1000 + n2), " component=\"scrape manager\""
                        " scrape_pool=", g("appname"), " target=http://", g("pod_ip"), ":9090/metrics msg=\"Scrape"
                        " finished\" samples=", _s(200 + n1 % 9000), " series_added=", _s(n2 % 40), " duration_ms=",
                        _s(n3 + 2), " node=", g("node_ip"))
            elif name == "pool":
                arr = J(iso_s.take(mi), ".", ms.take(mi), " ", L, " [pool-monitor] ", _take(DEPS, n3),
                        " stats (total=", _s(20 + n3 % 20), ", active=", _s(n2 % 20), ", idle=", _s(n2 % 17),
                        ", waiting=", _s(n3 % 3), ", acquire_p99_ms=", _s(n2 % 50), ")")
            elif name == "config":
                keys = J(*[pc.if_else(pa.array(((n1 >> q) & 1) == 1), J(_take(CONFIG_KEYS, q + n3), ","),
                                      pa.scalar("")) for q in range(8)])
                arr = J(iso_s.take(mi), ".", ms.take(mi), " ", L, " [config-watcher] reloaded settings from"
                        " /etc/", g("appname"), "/config.yaml revision=", _s(n1 % 5000), " changed=[", keys,
                        "] took=", _s(n3 % 20), "ms checksum=", hex64(khash(self.K["flag"], c["rid"][m])))
            else:   # job, jobfail
                stk = self.stacks.take(pa.array(app * 16 + n3 % 16))
                job = J("{\"ts\":\"", iso, "\",\"level\":\"", Ll, "\",\"logger\":\"", logger, "\",\"msg\":\"",
                        "job failed" if name == "jobfail" else "job finished", "\",\"job\":\"", _take(JOBS, n3 + app),
                        "\",\"run_id\":\"", hex64(khash(self.K["flag"], c["rid"][m] + np.uint64(1))),
                        "\",\"duration_ms\":", _s(n1 % 90000), ",\"processed\":", _s(n1), ",\"failed\":",
                        _s(n2 % 7), ",\"batches\":", _s(1 + n2 % 40), ",\"source\":\"", _take(DEPS, n2),
                        "\",\"next_run\":\"", iso_s.take(mi), "Z\"}")
                arr = J(job, "\n", stk) if name == "jobfail" else job
            assert len(arr) == len(m), name
            out_parts.append(arr)
            order.append(m)
        allv = pa.concat_arrays([p.cast(pa.string()) for p in out_parts])
        pos = np.concatenate(order)
        inv = np.empty(n, np.int64)
        inv[pos] = np.arange(n)
        return allv.take(pa.array(inv))


# ------------------------------------------------------------------ files
_PLAN = None


def _init(tier, seed):
    global _PLAN
    _PLAN = Plan(tier, seed)


def _sha_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for blk in iter(lambda: f.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()


def _work(job):
    f, out_dir = job
    plan = _PLAN
    R, N = plan.tier.rows_per_file, plan.tier.rows
    a, b = f * R, min((f + 1) * R, N)
    rel = "%s/part-%06d.parquet" % (SIGNAL, f)
    path = os.path.join(out_dir, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    w = pq.ParquetWriter(tmp, W2_SCHEMA, **WRITER_OPTS)
    acc = None
    s1 = s2 = s3 = 0
    t_first = t_last = None
    for lo in range(a, b, ROW_GROUP):
        hi = min(b, lo + ROW_GROUP)
        cols, cnt = plan.table(lo, hi)
        t = pa.Table.from_arrays([cols[fl.name] if cols[fl.name].type == fl.type else cols[fl.name].cast(fl.type)
                                  for fl in W2_SCHEMA], schema=W2_SCHEMA)
        w.write_table(t, row_group_size=PARQUET_ROW_GROUP)
        ri = np.arange(lo, hi, dtype=np.int64)
        s1 += int((ri % P).sum())
        s2 += int(((ri * 7919) % P).sum())
        s3 += int(pc.sum(pc.binary_length(t["message"])).as_py() or 0)
        ts = t["timestamp"].cast(pa.int64())
        t_first = int(ts[0].as_py()) if t_first is None else t_first
        t_last = int(ts[-1].as_py())
        acc = _merge(acc, cnt)
    w.close()
    os.replace(tmp, path)
    return {"path": rel, "signal": SIGNAL, "rows": b - a, "row_id_first": a, "row_id_last": b - 1,
            "bytes": os.path.getsize(path), "sha256": _sha_file(path), "ts_first_ns": t_first, "ts_last_ns": t_last,
            "_sums": [s1, s2, s3], "_counts": acc}


def _merge(acc, cnt):
    if acc is None:
        return {k: (dict(v) if isinstance(v, dict) else v) for k, v in cnt.items()}
    for k, v in cnt.items():
        if isinstance(v, dict):
            d = acc[k]
            for kk, vv in v.items():
                d[kk] = d.get(kk, 0) + vv
        elif isinstance(v, list):
            acc[k] = [x + y for x, y in zip(acc[k], v)]
        elif k == "msg_max":
            acc[k] = max(acc[k], v)
        else:
            acc[k] += v
    return acc


def _hist_stats(hist, total_bytes, rows, mx):
    c = np.cumsum(hist)

    def q(p):
        return int(np.searchsorted(c, p * c[-1]) * 16 + 8) if c[-1] else 0
    return {"mean": round(total_bytes / rows, 1) if rows else 0, "p50": q(0.5), "p90": q(0.9), "p99": q(0.99),
            "max": mx, "note": "p50/p90/p99 to 16 bytes (a histogram of 16-byte bins)"}


def generate(out_dir, tier_name="S", seed=42, workers=1, overrides=None):
    """Write the tier's Parquet files, manifest.json (SHA-256 per file) and pools.json into out_dir."""
    tier = Tier(**{**asdict(TIERS[tier_name]), **(overrides or {})})
    t0 = time.time()
    plan = Plan(tier, seed)
    nf = (tier.rows + tier.rows_per_file - 1) // tier.rows_per_file
    jobs = [(f, out_dir) for f in range(nf)]
    if workers <= 1:
        global _PLAN
        _PLAN = plan
        results = [_work(j) for j in jobs]
    else:
        with get_context("spawn").Pool(workers, initializer=_init, initargs=(tier, seed)) as pool:
            results = list(pool.imap(_work, jobs, chunksize=1))
    files = sorted(results, key=lambda r: r["path"])
    sums, acc = [0, 0, 0], None
    for r in files:
        for i, v in enumerate(r.pop("_sums")):
            sums[i] += v
        acc = _merge(acc, r.pop("_counts"))
    pools = build_pools(plan, acc)
    rows = tier.rows
    top = sorted(acc["pods"].values(), reverse=True)
    manifest = {
        "generator": "obgen", "workload": "w2", "version": __version__, "pyarrow": pa.__version__,
        "numpy": np.__version__, "tier": asdict(tier), "seed": seed,
        "window": {"start_ns": plan.start_ns, "end_ns": plan.end_ns, "end": tier.end},
        "row_order": "ascending timestamp within each file and across the files",
        "timestamps": {"w2": "nanoseconds"}, "rows": {"w2": rows},
        "columns": COLUMNS, "not_loaded": {"row_id": "the generator's row position; no table or index has it"},
        "shape": {"apps": len(APPS), "namespaces": len(NAMESPACES), "containers": CONTAINERS,
                  "pods": len(acc["pods"]), "nodes": tier.nodes, "clients": plan.clients, "users": tier.users,
                  "libraries": tier.libraries, "levels": dict(zip(LEVELS, acc["level"])),
                  "trace_rows": acc["trace_rows"], "traces": acc["traces"], "hops": acc["hops"],
                  "rows_per_trace": round(acc["trace_rows"] / acc["traces"], 3) if acc["traces"] else 0,
                  "rows_per_hop": round(acc["trace_rows"] / acc["hops"], 3) if acc["hops"] else 0,
                  "nonascii_rows": acc["nonascii_rows"],
                  "message_bytes": _hist_stats(acc["msg_hist"], sums[2], rows, acc["msg_max"]),
                  "container_rows": dict(zip(CONTAINERS, acc["container"])),
                  "namespace_rows": dict(zip(NAMESPACES, acc["namespace"])),
                  "app_rows": dict(zip(APPS, acc["app"])),
                  "top_pod_share": {"top1": round(top[0] / rows, 5) if top else 0,
                                    "top10": round(sum(top[:10]) / rows, 5),
                                    "top100": round(sum(top[:100]) / rows, 5)}},
        # the row-id sums taken modulo P per row and of the total, so every checksum stays below P
        "checksums": {"w2": {"count": rows, "sum_rid_mod_p": sums[0] % P, "sum_rid7919_mod_p": sums[1] % P,
                             "sum_message_bytes": sums[2]}},
        "files": files,
    }
    with open(os.path.join(out_dir, "manifest.json"), "w") as f:
        json.dump(manifest, f, indent=1, sort_keys=True)
    with open(os.path.join(out_dir, "pools.json"), "w") as f:
        json.dump(pools, f, indent=1, sort_keys=True)
    wall = time.time() - t0
    with open(os.path.join(out_dir, "gen-report.json"), "w") as f:
        json.dump({"wall_s": round(wall, 2), "workers": workers}, f, indent=1)
    return manifest, pools, wall


# ------------------------------------------------------------------ pools (literal sets, D-94)
def _sample_bursts(plan, n, salt):
    """n burst numbers spread over the range (deterministic), never the last, possibly partial, burst."""
    nb = max(1, plan.tier.rows // BURST - 1)
    return [min(nb - 1, int((k + 0.5) * nb / n) + int(khash(derive_key(plan.seed, "w2:s:" + salt),
                                                         np.array([k], np.uint64))[0] % np.uint64(5)))
            for k in range(n)]


ACCT_LIKE = re.compile(r"[0-9]{12}")


def build_pools(plan, acc) -> dict:
    """pools.json: every literal list the W2 catalog draws from, with each element's row count, counted exactly on
    the generated rows of the sampled bursts (a trace, a hop and its request id never leave their burst), so a
    literal set is never empty by construction."""
    trace_ids, span_ids, request_ids, ct, cr, crq = [], [], [], [], [], []
    for k, blk in enumerate(_sample_bursts(plan, 72, "trace")):
        c, _ = plan.table(blk * BURST, blk * BURST + BURST)
        tr, sp, rq = c["trace_id"].to_pylist(), c["span_id"].to_pylist(), c["request_id"].to_pylist()
        cont, msg = c["container"].to_pylist(), c["message"].to_pylist()
        sizes = {}
        for x in tr:
            if x:
                sizes[x] = sizes.get(x, 0) + 1
        # the k-th sample takes a trace of the burst by a seeded rank among the traces of 2 lines or more whose
        # ids hold no run of 12 digits (a pooled literal never looks like an account id: reports print literals)
        ids = {}
        for i, t in enumerate(tr):
            if t:
                ids.setdefault(t, set()).update((t, sp[i], rq[i]))
        clean = {t for t, v in ids.items() if not any(ACCT_LIKE.search(x) for x in v)}
        cand = sorted(t for t, v in sizes.items() if v >= 2 and t in clean) or sorted(clean) or sorted(sizes)
        t = cand[int(khash(derive_key(plan.seed, "w2:s:pick"), np.array([k], np.uint64))[0] % np.uint64(len(cand)))]
        rows = [i for i, x in enumerate(tr) if x == t]
        trace_ids.append({"value": t, "rows": len(rows)})
        r0 = rows[len(rows) // 2]
        span_ids.append({"value": sp[r0], "rows": sp.count(sp[r0])})
        q = rq[r0]
        hop_rows = [i for i, x in enumerate(rq) if x == q]
        request_ids.append({"value": q, "rows": sum(1 for m in msg if q in split_by_non_alpha(m))})
        ct.append({"value": "%s|%s" % (cont[rows[0]], t), "rows": sum(1 for i in rows if cont[i] == cont[rows[0]])})
        cq = cont[hop_rows[-1]]
        cr.append({"value": "%s|%s" % (cq, q), "rows": sum(1 for i, m in enumerate(msg)
                                                            if cont[i] == cq and q in split_by_non_alpha(m))})
        tok = split_by_non_alpha(msg[hop_rows[0]])
        common = [x for x in COMMON_TOKENS if x in tok]
        w = common[k % len(common)] if common else "id"
        crq.append({"value": "%s|%s" % (w, q), "rows": sum(1 for m in msg if {w, q} <= set(split_by_non_alpha(m)))})
    keys = sorted(acc["pods"].items(), key=lambda kv: (-kv[1], kv[0]))
    uk, _, names = plan.pod_names(np.array([k for k, _ in keys[:72]], np.int64))
    name_of = dict(zip(uk.tolist(), names))
    pods = [{"value": name_of[k], "rows": int(n)} for k, n in keys[:72]]
    return {"workload": "w2", "trace_ids": trace_ids, "span_ids": span_ids, "request_ids": request_ids,
            "container_trace": ct, "container_request": cr, "common_request": crq,
            "common_tokens": [{"value": x} for x in COMMON_TOKENS], "pods": pods,
            "containers": [{"value": x, "rows": int(n)} for x, n in zip(CONTAINERS, acc["container"])],
            "namespaces": [{"value": x, "rows": int(n)} for x, n in zip(NAMESPACES, acc["namespace"])]}


# ------------------------------------------------------------------ data check (standing rule)
FORBIDDEN = [
    ("twelve-digit number (account id form)", re.compile(r"(?<![0-9A-Za-z])\d{12}(?![0-9A-Za-z])")),
    ("instance id", re.compile(r"\bi-[0-9a-f]{8}(?:[0-9a-f]{9})?\b")),
    ("cloud host name", re.compile(r"\b(?:ip-\d{1,3}-\d{1,3}-\d{1,3}-\d{1,3}|[\w.-]*\.(?:compute\.internal|amazonaws"
                                   r"\.com|ec2\.internal|corp\.[a-z]+\.com))\b", re.I)),
    ("ARN", re.compile(r"\barn:aws[\w-]*:", re.I)),
]
IPV4 = re.compile(r"(?<![0-9.])(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?![0-9.])")
_DOC_NETS = ((192, 0, 2), (198, 51, 100), (203, 0, 113))


def ip_allowed(a: int, b: int, c: int, d: int) -> bool:
    """The documentation ranges of RFC 5737 and the benchmarking block of RFC 2544 (D-349), nothing else."""
    return (a, b, c) in _DOC_NETS or (a == BENCH_NET[0] and b in (BENCH_NET[1], BENCH_NET[1] + 1))


def check_values(values) -> list:
    """Problems in a list of strings: forbidden forms and any IPv4 address outside the allowed ranges."""
    out = []
    for v in values:
        if not v:
            continue
        for what, rx in FORBIDDEN:
            if rx.search(v):
                out.append("%s: %r" % (what, v[:120]))
        for m in IPV4.finditer(v):
            q = tuple(int(x) for x in m.groups())
            if max(q) <= 255 and not ip_allowed(*q):
                out.append("address outside the allowed ranges: %r" % v[:120])
    return out


# the same forms for the vectorised scan (RE2: no look-around)
FORBIDDEN_RE2 = [
    ("twelve-digit number (account id form)", r"(?:^|[^0-9A-Za-z])\d{12}(?:$|[^0-9A-Za-z])"),
    ("instance id", r"\bi-[0-9a-f]{8}(?:[0-9a-f]{9})?\b"),
    ("cloud host name", r"(?i)\b(?:ip-\d{1,3}-\d{1,3}-\d{1,3}-\d{1,3}|[\w.-]*\.(?:compute\.internal|amazonaws\.com|"
                        r"ec2\.internal|corp\.[a-z]+\.com))\b"),
    ("ARN", r"(?i)\barn:aws[\w-]*:"),
]


def _check_file(path, batch_rows=ROW_GROUP):
    """(path, rows, problems, sha256) of one file, read in batches of `batch_rows` so a tier M file (10M rows) needs
    about one batch of memory per worker; the file's SHA-256 is computed here too, so the workers hash in parallel."""
    sha = _sha_file(path)
    try:
        pf = pq.ParquetFile(path)
    except Exception as e:  # noqa: BLE001  an unreadable file is a problem of the dataset, not of the check
        return path, -1, ["unreadable: %s" % str(e)[:200]], sha
    hits, ips, rows = {}, {}, 0
    names = [f.name for f in pf.schema_arrow if pa.types.is_string(f.type)]
    try:
        for b in pf.iter_batches(batch_size=batch_rows, columns=names):
            rows += b.num_rows
            for name in names:
                arr = b.column(name)
                for what, rx in FORBIDDEN_RE2:
                    k = pc.sum(pc.match_substring_regex(arr, rx)).as_py() or 0
                    if k:
                        hits[(what, name)] = hits.get((what, name), 0) + k
                ipm = pc.extract_regex(arr, r"(?P<ip>\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})")
                if ipm.null_count < len(ipm):
                    ips.setdefault(name, set()).update(pc.unique(pc.struct_field(ipm, [0]).drop_null()).to_pylist())
    except Exception as e:  # noqa: BLE001
        return path, -1, ["unreadable: %s" % str(e)[:200]], sha
    probs = ["%s: %s rows of %s" % (what, k, name) for (what, name), k in hits.items()]
    for name in names:
        probs += ["%s in %s" % (p, name) for p in check_values(sorted(ips.get(name) or ())) if p.startswith("address")]
    return path, rows, probs, sha


def check_dataset(d, workers=1) -> dict:
    """The W2 data check: every file's SHA-256 and rows against the manifest, the forbidden values over every
    string column, the pools file the same way, and the shape the catalog relies on (the containers)."""
    man = json.load(open(os.path.join(d, "manifest.json")))
    pools = json.load(open(os.path.join(d, "pools.json")))
    problems = []
    paths = [os.path.join(d, f["path"]) for f in man["files"]]
    if workers <= 1:
        res = [_check_file(p) for p in paths]
    else:
        with get_context("spawn").Pool(workers) as pool:
            res = list(pool.imap(_check_file, paths))
    rows = 0
    for (p, n, pr, sha), f in zip(res, man["files"]):
        if sha != f["sha256"]:
            problems.append("sha256 differs: %s" % f["path"])
        rows += max(n, 0)
        if n != f["rows"]:
            problems.append("rows differ: %s %d vs %d" % (f["path"], n, f["rows"]))
        problems += ["%s: %s" % (os.path.basename(p), x) for x in pr]
    if rows != man["rows"]["w2"]:
        problems.append("total rows %d vs manifest %d" % (rows, man["rows"]["w2"]))
    pv = []
    for k, v in pools.items():
        if isinstance(v, list):
            pv += [str(x.get("value") if isinstance(x, dict) else x) for x in v]
    problems += ["pools.json: %s" % p for p in check_values(pv)]
    if man["shape"]["containers"] != CONTAINERS:
        problems.append("containers: %d values, not the %d of the generator" % (len(man["shape"]["containers"]),
                                                                                len(CONTAINERS)))
    for k in ("trace_ids", "span_ids", "request_ids", "container_trace", "container_request", "common_request",
              "pods"):
        if not pools.get(k) or any(int(x.get("rows") or 0) < 1 for x in pools[k]):
            problems.append("pools.json: %s has an empty element or none" % k)
    return {"ok": not problems, "rows": rows, "files": len(paths), "problems": problems[:200]}


def digest(d) -> str:
    """SHA-256 of manifest.json (the dataset's identity, recorded for a round)."""
    return _sha_file(os.path.join(d, "manifest.json"))
