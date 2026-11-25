# SPDX-License-Identifier: Apache-2.0
"""W2, the second workload: one table of Kubernetes container log lines (27 columns), generated from scratch.

W2 is modelled on the public description of a one-billion-log benchmark of container logs (one wide table, an index
on the message text, skip indexes on three identifier columns, no index on a low-cardinality container column, 19
queries over the whole data range). It shares no code, schema, query text, data or vocabulary with that benchmark:
every name, template and word below is our own.

Determinism: every value of row i is a pure function of (seed, i) through keyed hashes (obgen.mix), so the bytes of a
file do not depend on the number of workers or on how rows are split into files; files hold rows in ascending time.

Columns (W2_SCHEMA; `row_id` is the 28th Parquet column and is loaded on no system):
  timestamp      ns, ascending; 7 days ending at the W1 window end, with a day/night rate curve
  level          TRACE DEBUG INFO WARN ERROR FATAL (skewed; the message template decides it)
  message        text: templates holding common tokens (request, id, ms, ...), level words, identifiers and rare
                 planted tokens (`zq` + 6 base-36 characters; one token per million rows, 20 rows each on average,
                 5 at tier XS); 1% of lines hold caseless
                 non-ASCII characters (a micro sign, an arrow, Japanese words), so the tokenizer proof covers them
  host, node     the node (worker) a pod runs on, and its host name under the reserved `.example` domain
  stream         stdout or stderr
  namespace      about 40 values; app, app_version: the app label (60 apps) and its version label
  pod            high cardinality (about 8k / 25k / 230k pods at XS / S / M): deployment pods restart and get new
                 names, stateful pods (`<app>-<n>`) live through the whole range
  container      exactly 8 values, about one eighth of the rows each
  pod_ip         192.0.2.0/24 (RFC 5737; pods share the 254 addresses over time)
  trace_id       32 hex on one group of 4 consecutive rows in 3 (the 4 rows share it), else empty
  span_id        16 hex when the row has a trace id, else empty
  request_id     24 hex, unique per row (a rare token of the message on the lines that print it)
  http_method, http_path, http_status, latency_ms, bytes   the request each line belongs to
  client_ip      198.51.100.0/24 and 203.0.113.0/24 (RFC 5737)
  tls_fingerprint 32 hex per client; user_id, session_id; region, zone, cluster (synthetic names)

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
ROW_GROUP = 262144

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
    clients: int = 50_000
    users: int = 1_000_000


TIERS = {
    "XS": Tier("XS", 1_000_000, rows_per_file=250_000, replica_scale=2.0, life_factor=4.0, nodes=12, clients=5_000,
               users=100_000),
    "S": Tier("S", 100_000_000),
    "M": Tier("M", 1_000_000_000, rows_per_file=10_000_000, replica_scale=20.0, life_factor=1.5, nodes=120,
              clients=200_000, users=5_000_000),
}

# ------------------------------------------------------------------ vocabulary (ours)
_APP_A = ["orders", "billing", "auth", "search", "inventory", "notify", "ledger", "media", "profile", "catalog",
          "shipping", "pricing", "reviews", "session", "report", "upload", "geo", "chat", "feed", "quota"]
_APP_B = ["api", "worker", "gateway"]
APPS = ["%s-%s" % (a, b) for b in _APP_B for a in _APP_A]                      # 60 apps
NAMESPACES = ["shop-%s" % w for w in ("core", "edge", "data", "jobs", "auth", "pay", "media", "ops", "web", "ml",
                                       "mail", "logs", "cdn", "geo", "chat", "feed", "risk", "tax", "crm", "bi")] + \
             ["team-%s" % w for w in ("amber", "birch", "cedar", "delta", "ember", "fjord", "grove", "harbor",
                                       "iris", "juniper", "kestrel", "lumen", "maple", "nova", "onyx", "pine",
                                       "quartz", "raven", "sable", "tundra")]   # 40 namespaces
CONTAINERS = ["app", "proxy", "log-agent", "metrics", "config-sync", "cache", "migrator", "watchdog"]
REGIONS = ["north-1", "north-2", "east-1", "west-1", "south-1", "central-1"]
CLUSTERS = ["kc-%s-%s" % (r, s) for r in REGIONS for s in ("a", "b")]              # 12 clusters
LIFE_H = [0.5, 1.0, 2.0, 4.0, 8.0, 24.0, 0.0]          # 0.0: a stateful app, its pods never restart
METHODS = ["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD"]
METHOD_W = [0.70, 0.18, 0.05, 0.03, 0.02, 0.02]
RESOURCES = ["orders", "carts", "users", "items", "invoices", "sessions", "tokens", "files", "reports", "events",
             "accounts", "prices", "stock", "reviews", "routes", "labels", "groups", "rules", "alerts", "jobs",
             "images", "videos", "notes", "tags", "teams", "plans", "quotes", "refunds", "returns", "coupons"]
STATUSES = [200, 201, 204, 301, 304, 400, 401, 403, 404, 409, 429, 500, 502, 503, 504]
STATUS_W = [0.80, 0.03, 0.02, 0.005, 0.03, 0.02, 0.01, 0.005, 0.03, 0.005, 0.005, 0.01, 0.01, 0.01, 0.01]
DEPS = ["pg-main", "pg-replica", "kv-store", "queue-bus", "blob-store", "search-node", "mail-relay", "auth-svc"]
OPS = ["fetch", "publish", "commit", "lookup", "upload", "refresh"]
ERRS = ["timeout after 30s", "connection reset by peer", "deadline exceeded", "too many open files",
        "upstream unavailable", "invalid response", "broken pipe", "quota exceeded"]
VERBS = ["load", "save", "parse", "send", "decode", "validate", "lock", "render"]
NOUNS = ["payload", "record", "batch", "manifest", "snapshot", "message", "token", "document"]
COMPONENTS = ["http.server", "db.pool", "scheduler", "consumer", "exporter", "router", "storage", "auth"]
CACHE_KEYS = ["user", "price", "stock", "session", "route", "feature", "geo", "rate"]
LEVELS = ["TRACE", "DEBUG", "INFO", "WARN", "ERROR", "FATAL"]
# message templates: (name, weight); the level comes from the template (access lines from their status)
TEMPLATES = [("access", 0.470), ("handled", 0.080), ("connect", 0.070), ("cache", 0.070), ("job", 0.070),
             ("retry", 0.050), ("fail", 0.040), ("probe", 0.060), ("gc", 0.050), ("config", 0.020),
             ("nonascii", 0.010), ("trace", 0.005), ("fatal", 0.001), ("audit", 0.00002)]
COMMON_TOKENS = ["request", "id", "ms", "info", "completed", "connection", "cache", "for"]
RARE_PREFIX = "zq"
NONASCII = [" \u00b5s \u2192 ", "\u51e6\u7406\u5b8c\u4e86"]       # micro sign + arrow; Japanese "processing done"
DOC_NETS = ["192.0.2.", "198.51.100.", "203.0.113."]            # RFC 5737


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


def rare_token(k: int, seed: int) -> str:
    return RARE_PREFIX + _b36(khash(derive_key(seed, "w2:rare"), np.array([k], np.uint64)), 6)[0].as_py()


def split_by_non_alpha(s: str) -> list:
    """The tokens ClickHouse `tokens(lower(s), 'splitByNonAlpha')` gives: ASCII letters lowered, then maximal runs of
    bytes that are ASCII letters or digits or any byte >= 0x80 (every non-ASCII byte is a token byte)."""
    b = bytes(c ^ 32 if 65 <= c <= 90 else c for c in s.encode("utf-8"))
    return [t.decode("utf-8", "replace") for t in re.findall(rb"[0-9a-z\x80-\xff]+", b)]


# ------------------------------------------------------------------ the plan of a tier (pure functions of seed)
class Plan:
    def __init__(self, tier: Tier, seed: int):
        self.tier, self.seed = tier, seed
        import datetime as dt
        end = dt.datetime.strptime(tier.end, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        self.end_ns = int(end.timestamp()) * NS
        self.start_ns = self.end_ns - tier.days * 86400 * NS
        self.K = {k: derive_key(seed, "w2:" + k) for k in (
            "app", "slot", "phase", "repl", "life", "cont", "tmpl", "trace", "th", "tl", "span", "req", "rq2",
            "meth", "path", "pid", "stat", "lat1", "lat2", "byte1", "byte2", "client", "user", "sess", "n1", "n2",
            "n3", "pick", "rare", "na", "tls", "jit", "node", "ip", "ver", "rs", "pod")}
        na = len(APPS)
        ua = unit_float(khash(self.K["repl"], np.arange(na, dtype=np.uint64)))
        self.replicas = np.maximum(1, np.round(tier.replica_scale * (1 + 4 * ua))).astype(np.int64)
        li = (khash(self.K["life"], np.arange(na, dtype=np.uint64)) % np.uint64(len(LIFE_H))).astype(np.int64)
        self.life_s = np.array([LIFE_H[i] * tier.life_factor * 3600 for i in li])          # 0: stateful
        self.app_w = 1.0 / np.power(np.arange(1, na + 1), 0.9)
        self.app_order = np.argsort(khash(self.K["app"], np.arange(na, dtype=np.uint64)))  # app of each Zipf rank
        self.n_rare = max(4, tier.rows // 1_000_000)
        self.rare_tokens = [rare_token(k, seed) for k in range(self.n_rare)]
        # time: the inverse of a day/night rate curve on a one-minute grid (monotone in the row index)
        mins = tier.days * 1440
        t = (np.arange(mins + 1) * 60.0)
        rate = 1.0 + 0.35 * np.sin(2 * np.pi * (t / 3600.0 - 8.0) / 24.0)
        cdf = np.concatenate([[0.0], np.cumsum((rate[:-1] + rate[1:]) / 2.0)])
        self._grid_t, self._grid_c = t, cdf / cdf[-1]

    # -- per-row columns (numpy), every one a function of the row index
    def times(self, rid):
        q = (rid.astype(np.float64) + 0.5) / self.tier.rows
        off = np.interp(q, self._grid_c, self._grid_t) * NS
        return self.start_ns + off.astype(np.int64)

    def core(self, rid, ts):
        K = self.K
        rank = _pick(unit_float(khash(K["app"], rid)), self.app_w)
        app = self.app_order[rank]
        slot = (khash(K["slot"], rid) % self.replicas[app].astype(np.uint64)).astype(np.int64)
        life = self.life_s[app]
        phase = unit_float(khash(K["phase"], app, slot)) * np.where(life > 0, life, 1.0)
        tsec = (ts - self.start_ns) / NS
        gen = np.where(life > 0, np.floor((tsec + phase) / np.where(life > 0, life, 1.0)), 0).astype(np.int64)
        podkey = (app.astype(np.int64) << 40) | (slot.astype(np.int64) << 24) | gen
        cont = (khash(K["cont"], rid) % np.uint64(len(CONTAINERS))).astype(np.int64)
        tmpl = _pick(unit_float(khash(K["tmpl"], rid)), [w for _, w in TEMPLATES])
        group = rid >> np.uint64(2)
        has_tr = (khash(K["trace"], group) % np.uint64(3)) == 0
        return {"app": app, "slot": slot, "gen": gen, "podkey": podkey, "cont": cont, "tmpl": tmpl,
                "group": group, "has_trace": has_tr}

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
        c = self.core(rid, ts)
        app, cont, tmpl = c["app"], c["cont"], c["tmpl"]
        uk, inv, pnames = self.pod_names(c["podkey"])
        pod = pa.array(pnames, pa.string()).take(pa.array(inv))
        nodes_u = self.node_of(uk)
        node_i = nodes_u[inv]
        cl_i = app % len(CLUSTERS)
        node_names = ["%s-n%03d" % (CLUSTERS[k % len(CLUSTERS)][3:], k) for k in range(T.nodes)]
        node = pa.array(node_names).take(pa.array(node_i))
        host = pa.array(["%s.%s.k8s.example" % (node_names[k], CLUSTERS[k % len(CLUSTERS)])
                         for k in range(T.nodes)]).take(pa.array(node_i))
        cluster = pa.array(CLUSTERS).take(pa.array(node_i % len(CLUSTERS)))
        region = pa.array([CLUSTERS[k % len(CLUSTERS)][3:-2] for k in range(T.nodes)]).take(pa.array(node_i))
        zone = pa.array(["%s-%s" % (CLUSTERS[k % len(CLUSTERS)][3:-2], "abc"[k % 3]) for k in range(T.nodes)]
                        ).take(pa.array(node_i))
        del cl_i
        ipn = (khash(K["ip"], uk) % np.uint64(254)).astype(np.int64)[inv]
        pod_ip = pc.binary_join_element_wise(pa.array(np.full(n, "192.0.2.")), pa.array((ipn + 1).astype(str)), "")
        gen = c["gen"]
        ver = pc.binary_join_element_wise(
            pa.array((1 + app % 3).astype(str)), pa.array((app % 7).astype(str)),
            pa.array(((gen // 2) % 40).astype(str)), ".")
        appname = pa.array(APPS).take(pa.array(app))
        ns = pa.array(NAMESPACES).take(pa.array(app % len(NAMESPACES)))
        container = pa.array(CONTAINERS).take(pa.array(cont))
        # trace and request ids
        g = c["group"]
        hasT = c["has_trace"]
        tr = hex128(khash(K["th"], g), khash(K["tl"], g))
        sp = hex64(khash(K["span"], rid))
        empty = pa.array([""] * n, pa.string())
        trace_id = pc.if_else(pa.array(hasT), tr, empty)
        span_id = pc.if_else(pa.array(hasT), sp, empty)
        req = pc.utf8_slice_codeunits(hex128(khash(K["req"], rid), khash(K["rq2"], rid)), 0, 24)
        # request context
        meth_i = _pick(unit_float(khash(K["meth"], rid)), METHOD_W)
        method = pa.array(METHODS).take(pa.array(meth_i))
        res_i = (khash(K["path"], rid) % np.uint64(len(RESOURCES))).astype(np.int64)
        pid = (khash(K["pid"], rid) % np.uint64(100000)).astype(np.int64)
        ver_i = (res_i % 2) + 1
        path = pc.binary_join_element_wise(pa.array(np.full(n, "/api/v")), pa.array(ver_i.astype(str)),
                                           pa.array(["/" + r + "/" for r in RESOURCES]).take(pa.array(res_i)),
                                           pa.array(pid.astype(str)), "")
        st_i = _pick(unit_float(khash(K["stat"], rid)), STATUS_W)
        status = np.asarray(STATUSES, np.int64)[st_i]
        u1 = np.maximum(unit_float(khash(K["lat1"], rid)), 1e-12)
        u2 = unit_float(khash(K["lat2"], rid))
        z = np.sqrt(-2.0 * np.log(u1)) * np.cos(2 * np.pi * u2)
        lat = np.round(np.exp(3.0 + 1.0 * z), 3)
        u3 = np.maximum(unit_float(khash(K["byte1"], rid)), 1e-12)
        z2 = np.sqrt(-2.0 * np.log(u3)) * np.cos(2 * np.pi * unit_float(khash(K["byte2"], rid)))
        nbytes = np.exp(7.0 + 1.5 * z2).astype(np.uint64)
        cli = (khash(K["client"], rid) % np.uint64(T.clients)).astype(np.int64)
        net = 1 + cli % 2
        client_ip = pc.binary_join_element_wise(pa.array(DOC_NETS).take(pa.array(net)),
                                                pa.array(((cli // 3) % 254 + 1).astype(str)), "")
        tls = hex128(khash(K["tls"], cli % 5000), khash(K["tls"], cli % 5000 + 77777))
        uid_i = (khash(K["user"], cli) % np.uint64(T.users)).astype(np.int64)
        user = pc.binary_join_element_wise(pa.array(np.full(n, "u")), pa.array(np.char.zfill(uid_i.astype(str), 8)), "")
        hour = (ts - self.start_ns) // (3600 * NS)
        sess = hex64(khash(K["sess"], uid_i, hour // 3))
        # level
        lvl = np.full(n, 2, np.int64)                                            # INFO
        names = [t for t, _ in TEMPLATES]
        ti = {t: i for i, t in enumerate(names)}
        acc = tmpl == ti["access"]
        lvl[acc & (status >= 400)] = 3
        lvl[acc & (status >= 500)] = 4
        n1 = (khash(K["n1"], rid) % np.uint64(5000)).astype(np.int64)
        n2 = (khash(K["n2"], rid) % np.uint64(64)).astype(np.int64)
        n3 = (khash(K["n3"], rid) % np.uint64(8)).astype(np.int64)
        for t, lv in (("handled", None), ("connect", None), ("cache", 1), ("job", None), ("retry", 3),
                      ("fail", 4), ("probe", 1), ("gc", 2), ("config", 2), ("nonascii", 2), ("trace", 0),
                      ("fatal", 5), ("audit", 2)):
            m = tmpl == ti[t]
            if lv is None:        # mostly INFO, some DEBUG
                lvl[m] = np.where(n3[m] == 0, 1, 2)
            else:
                lvl[m] = lv
        level = pa.array(LEVELS).take(pa.array(lvl))
        stream = pa.array(["stdout", "stderr"]).take(pa.array((lvl >= 3).astype(np.int64)))
        # rare planted tokens (audit lines)
        rare_k = (khash(K["rare"], rid) % np.uint64(self.n_rare)).astype(np.int64)
        msg = self._messages(n, tmpl, ti, lvl, method, path, status, lat, nbytes, req, user, n1, n2, n3, app,
                             rare_k)
        cols = {"row_id": pa.array(rid), "timestamp": pa.array(ts, pa.timestamp("ns", tz="UTC")), "level": level,
                "message": msg, "host": host, "stream": stream, "namespace": ns, "pod": pod, "container": container,
                "node": node, "app": appname, "app_version": ver, "pod_ip": pod_ip, "trace_id": trace_id,
                "span_id": span_id, "request_id": req, "http_method": method, "http_path": path,
                "http_status": pa.array(status, pa.uint16()), "latency_ms": pa.array(lat),
                "bytes": pa.array(nbytes), "client_ip": client_ip, "tls_fingerprint": tls, "user_id": user,
                "session_id": sess, "region": region, "zone": zone, "cluster": cluster}
        aud = tmpl == ti["audit"]
        counts = {
            "pods": dict(zip(uk.tolist(), np.bincount(inv, minlength=len(uk)).tolist())),
            "rare": np.bincount(rare_k[aud], minlength=self.n_rare).tolist(),
            "rare_container": np.bincount(rare_k[aud] * 8 + cont[aud], minlength=self.n_rare * 8).tolist(),
            "container": np.bincount(cont, minlength=8).tolist(),
            "namespace": np.bincount(app % len(NAMESPACES), minlength=len(NAMESPACES)).tolist(),
            "level": np.bincount(lvl, minlength=6).tolist(),
            "template": np.bincount(tmpl, minlength=len(TEMPLATES)).tolist(),
            "trace_rows": int(hasT.sum()),
        }
        return cols, counts

    def _messages(self, n, tmpl, ti, lvl, method, path, status, lat, nbytes, req, user, n1, n2, n3, app, rare_k):
        out_parts, order = [], []
        lvlw = pa.array(LEVELS)

        def s(x):
            return pa.array(np.asarray(x).astype(str))

        def take(vocab, idx):
            return pa.array(vocab).take(pa.array(np.asarray(idx, np.int64) % len(vocab)))
        J = pc.binary_join_element_wise
        for name, i in ti.items():
            m = np.flatnonzero(tmpl == i)
            if not len(m):
                continue
            k = len(m)
            mi = pa.array(m)
            L = lvlw.take(pa.array(lvl[m]))
            a, b, c = n1[m], n2[m], n3[m]
            if name == "access":
                lat_s = pc.cast(pa.array(np.round(lat[m]).astype(np.int64)), pa.string())
                arr = J(method.take(mi), pa.scalar(" "), path.take(mi), pa.scalar(" "), s(status[m]),
                        pa.scalar(" "), lat_s, pa.scalar("ms "), pa.array(nbytes[m].astype(str)),
                        pa.scalar("B request_id="), req.take(mi), pa.scalar(" user="), user.take(mi), "")
            elif name == "handled":
                arr = J(L, pa.scalar(" http.server: handled request "), req.take(mi), pa.scalar(" in "), s(a % 900),
                        pa.scalar(" ms"), "")
            elif name == "connect":
                arr = J(L, pa.scalar(" db.pool: connection to "), take(DEPS, a), pa.scalar(":"), s(5400 + b),
                        pa.scalar(" established after "), s(a % 300), pa.scalar(" ms"), "")
            elif name == "cache":
                arr = J(L, pa.scalar(" cache: "), take(["hit", "miss"], c), pa.scalar(" for key "),
                        take(CACHE_KEYS, b), pa.scalar(":"), s(a), "")
            elif name == "job":
                arr = J(L, pa.scalar(" worker: job J"), s(a * 64 + b), pa.scalar(" completed in "), s(a % 2000),
                        pa.scalar(" ms, "), s(b), pa.scalar(" items processed"), "")
            elif name == "retry":
                arr = J(L, pa.scalar(" client: retrying "), take(OPS, b), pa.scalar(" (attempt "), s(1 + c % 5),
                        pa.scalar(" of 5) after "), take(ERRS, a), "")
            elif name == "fail":
                arr = J(L, pa.scalar(" "), take(COMPONENTS, c), pa.scalar(": failed to "), take(VERBS, b),
                        pa.scalar(" "), take(NOUNS, a), pa.scalar(": "), take(ERRS, a // 8), "")
            elif name == "probe":
                arr = J(L, pa.scalar(" probe: readiness check passed in "), s(a % 50), pa.scalar("ms"), "")
            elif name == "gc":
                arr = J(L, pa.scalar(" runtime: GC pause "), s(a % 400), pa.scalar("ms, heap "), s(64 + a % 900),
                        pa.scalar("MB of 1024MB"), "")
            elif name == "config":
                arr = J(L, pa.scalar(" config: reloaded settings from /etc/"), pa.array(APPS).take(pa.array(app[m])),
                        pa.scalar("/config.yaml (revision "), s(a), pa.scalar(")"), "")
            elif name == "nonascii":
                v = c % 2
                arr = pc.if_else(pa.array(v == 0),
                                 J(L, pa.scalar(" queue: dispatch latency "), s(a), pa.scalar(NONASCII[0]),
                                   take(DEPS, b), ""),
                                 J(L, pa.scalar(" batch: " + NONASCII[1] + " job J"), s(a * 64 + b), ""))
            elif name == "trace":
                arr = J(L, pa.scalar(" router: matched route "), path.take(mi), pa.scalar(" to handler "),
                        take(COMPONENTS, b), "")
            elif name == "fatal":
                arr = J(L, pa.scalar(" "), take(COMPONENTS, c), pa.scalar(": unrecoverable state, shutting down "
                                                                         "(exit code "), s(1 + b), pa.scalar(")"), "")
            else:   # audit: a rare planted token on a line that also holds the common token `request`
                arr = J(L, pa.scalar(" audit: event "), take(self.rare_tokens, rare_k[m]), pa.scalar(" recorded for request "),
                        req.take(mi), "")
            assert len(arr) == k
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
        w.write_table(t, row_group_size=ROW_GROUP)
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
        else:
            acc[k] += v
    return acc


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
    manifest = {
        "generator": "obgen", "workload": "w2", "version": __version__, "pyarrow": pa.__version__,
        "numpy": np.__version__, "tier": asdict(tier), "seed": seed,
        "window": {"start_ns": plan.start_ns, "end_ns": plan.end_ns, "end": tier.end},
        "row_order": "ascending timestamp within each file and across the files",
        "timestamps": {"w2": "nanoseconds"}, "rows": {"w2": tier.rows},
        "columns": COLUMNS, "not_loaded": {"row_id": "the generator's row position; no table or index has it"},
        "shape": {"apps": len(APPS), "namespaces": len(NAMESPACES), "containers": CONTAINERS,
                  "pods": len(acc["pods"]), "nodes": tier.nodes, "clients": tier.clients, "users": tier.users,
                  "rare_tokens": plan.n_rare, "templates": {t: c for (t, _), c in zip(TEMPLATES, acc["template"])},
                  "levels": dict(zip(LEVELS, acc["level"])), "trace_rows": acc["trace_rows"]},
        # the row-id sums taken modulo P per row and of the total, so every checksum stays below P
        "checksums": {"w2": {"count": tier.rows, "sum_rid_mod_p": sums[0] % P, "sum_rid7919_mod_p": sums[1] % P,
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
def _sample_rows(plan, n, salt):
    """n row ids spread over the range, each moved to the first row of the next trace group (deterministic)."""
    N = plan.tier.rows
    out = []
    for k in range(n):
        g = int((k + 0.5) * (N // 4) / n) + int(khash(derive_key(plan.seed, "w2:s:" + salt),
                                                     np.array([k], np.uint64))[0] % np.uint64(7))
        for _ in range(64):
            if 4 * g + 3 < N and bool(khash(plan.K["trace"], np.array([g], np.uint64))[0] % np.uint64(3) == 0):
                break
            g += 1
        out.append(4 * g)
    return out


def build_pools(plan, acc) -> dict:
    """pools.json: every literal list the W2 catalog draws from, with each element's row count where it is known
    from the generation counters (so a literal set is never empty by construction)."""
    rows = _sample_rows(plan, 72, "trace")
    tab = {}
    for r in rows:
        c, _ = plan.table(r, r + 4)
        tab[r] = c
    trace_ids = [{"value": tab[r]["trace_id"][0].as_py(), "rows": 4} for r in rows]
    span_ids = [{"value": tab[r]["span_id"][1].as_py(), "rows": 1} for r in rows]
    request_ids = [{"value": tab[r]["request_id"][2].as_py(), "rows": 1} for r in rows]
    ct = [{"value": "%s|%s" % (tab[r]["container"][0].as_py(), tab[r]["trace_id"][0].as_py()),
           "rows": sum(1 for j in range(4) if tab[r]["container"][j].as_py() == tab[r]["container"][0].as_py())}
          for r in rows]
    rare = [{"value": rare_token(k, plan.seed), "rows": int(n)} for k, n in enumerate(acc["rare"]) if n > 0]
    rc = []
    for k in range(plan.n_rare):
        for ci in range(8):
            n = acc["rare_container"][k * 8 + ci]
            if n > 0 and len(rc) < 72 and (k * 8 + ci) % 3 == 0:
                rc.append({"value": "%s|%s" % (CONTAINERS[ci], rare_token(k, plan.seed)), "rows": int(n)})
    # pods: the stateful pods (whole range) by rows, then the busiest deployment pods
    keys = sorted(acc["pods"].items(), key=lambda kv: (-kv[1], kv[0]))
    uk, _, names = plan.pod_names(np.array([k for k, _ in keys[:72]], np.int64))
    name_of = dict(zip(uk.tolist(), names))
    pods = [{"value": name_of[k], "rows": int(n)} for k, n in keys[:72]]
    common = [{"value": t} for t in COMMON_TOKENS]
    # the audit lines that hold a rare token also hold `request`, `info` and `for`
    pairs = [{"value": "%s|%s" % (("request", "info", "for")[i % 3], r["value"]), "rows": r["rows"]}
             for i, r in enumerate(rare)]
    doc = {"workload": "w2", "trace_ids": trace_ids, "span_ids": span_ids, "request_ids": request_ids,
           "container_trace": ct, "rare_tokens": rare[:72], "container_rare": rc, "common_tokens": common,
           "common_rare": pairs[:72], "pods": pods, "containers": [{"value": c} for c in CONTAINERS],
           "namespaces": [{"value": x, "rows": int(n)} for x, n in zip(NAMESPACES, acc["namespace"])]}
    return doc


# ------------------------------------------------------------------ data check (standing rule)
FORBIDDEN = [
    ("twelve-digit number (account id form)", re.compile(r"(?<![0-9A-Za-z])\d{12}(?![0-9A-Za-z])")),
    ("instance id", re.compile(r"\bi-[0-9a-f]{8}(?:[0-9a-f]{9})?\b")),
    ("cloud host name", re.compile(r"\b(?:ip-\d{1,3}-\d{1,3}-\d{1,3}-\d{1,3}|[\w.-]*\.(?:compute\.internal|amazonaws"
                                   r"\.com|ec2\.internal|corp\.[a-z]+\.com))\b", re.I)),
    ("ARN", re.compile(r"\barn:aws[\w-]*:", re.I)),
]
IPV4 = re.compile(r"(?<![0-9.])(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?![0-9.])")


def ip_allowed(a: int, b: int, c: int, d: int) -> bool:
    """The documentation ranges of RFC 5737 only."""
    return (a, b, c) in ((192, 0, 2), (198, 51, 100), (203, 0, 113))


def check_values(values) -> list:
    """Problems in a list of strings: forbidden forms and any IPv4 address outside the RFC 5737 ranges."""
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
    string column, the pools file the same way, and the shape the catalog relies on (8 containers)."""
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
    if len(man["shape"]["containers"]) != 8:
        problems.append("containers: %d values, not 8" % len(man["shape"]["containers"]))
    return {"ok": not problems, "rows": rows, "files": len(paths), "problems": problems[:200]}


def digest(d) -> str:
    """SHA-256 of manifest.json (the dataset's identity, recorded for a round)."""
    return _sha_file(os.path.join(d, "manifest.json"))
