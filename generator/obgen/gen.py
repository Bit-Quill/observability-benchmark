# SPDX-License-Identifier: Apache-2.0
"""Deterministic amplification of a seed into canonical Parquet (logs, spans).

Determinism guarantee: the bytes of every output file depend only on (seed tables, tier parameters, seed integer,
obgen version, pyarrow version). They do not depend on the number of workers, because
  * every random draw is a keyed hash of a global index (instance id, row position), never a stateful RNG;
  * the row space is cut into fixed-size files; a file is produced from the fixed-size instance chunks that overlap
    it, and a chunk is a pure function of its index.
"""
import hashlib
import json
import math
import os
import time
from dataclasses import asdict, dataclass, field
from multiprocessing import get_context

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from . import __version__
from .mix import derive_key, hex64, hex128, khash, unit_float

NS = 10**9
MAPT = pa.map_(pa.string(), pa.string())
EVENT_OUT = pa.struct([("time", pa.timestamp("ns", tz="UTC")), ("name", pa.string()), ("attributes", MAPT)])

LOGS_SCHEMA = pa.schema([
    ("row_id", pa.uint64()), ("timestamp", pa.timestamp("ns", tz="UTC")),
    ("observed_timestamp", pa.timestamp("ns", tz="UTC")), ("trace_id", pa.string()), ("span_id", pa.string()),
    ("trace_flags", pa.uint8()), ("severity_text", pa.string()), ("severity_number", pa.uint8()),
    ("service_name", pa.string()), ("service_version", pa.string()), ("host_name", pa.string()),
    ("k8s_namespace_name", pa.string()), ("k8s_pod_name", pa.string()), ("session_id", pa.string()),
    ("user_id", pa.string()), ("body", pa.string()), ("scope_name", pa.string()), ("scope_version", pa.string()),
    ("resource_attributes", MAPT), ("log_attributes", MAPT)])

SPANS_SCHEMA = pa.schema([
    ("row_id", pa.uint64()), ("timestamp", pa.timestamp("ns", tz="UTC")), ("trace_id", pa.string()),
    ("span_id", pa.string()), ("parent_span_id", pa.string()), ("trace_state", pa.string()),
    ("span_name", pa.string()), ("span_kind", pa.string()), ("service_name", pa.string()),
    ("service_version", pa.string()), ("host_name", pa.string()), ("k8s_pod_name", pa.string()),
    ("session_id", pa.string()), ("user_id", pa.string()), ("duration_ns", pa.int64()),
    ("status_code", pa.string()), ("status_message", pa.string()), ("http_route", pa.string()),
    ("http_status_code", pa.int32()), ("scope_name", pa.string()), ("scope_version", pa.string()),
    ("resource_attributes", MAPT), ("span_attributes", MAPT), ("events", pa.list_(EVENT_OUT))])


@dataclass
class Tier:
    name: str
    spans: int                      # target span rows (actual is the sum over whole traces)
    logs: int                       # target log rows (linked logs follow the traces; standalone logs fill the rest)
    end: str = "2026-01-08T00:00:00Z"
    days: int = 7
    replicas: int = 8               # pods per service
    nodes: int = 24                 # hosts
    users: int = 200000             # user population (Zipf-like draw)
    rows_per_file: int = 1_000_000
    chunk_instances: int = 4096
    incidents: bool = True


TIERS = {
    "XS": Tier("XS", 100_000, 100_000, rows_per_file=100_000, replicas=4, nodes=8, users=5000),
    "S": Tier("S", 10_000_000, 10_000_000),
    "M": Tier("M", 1_000_000_000, 1_000_000_000, replicas=32, nodes=96, users=5_000_000, rows_per_file=10_000_000),
}

# Scripted incidents, relative to the fixed window end E (seconds). Service names are the demo's.
INCIDENTS = [
    {"id": "INC1-error-burst", "service": "payment", "from_s": -50 * 60, "to_s": -35 * 60, "error_pct": 40,
     "status_message": "charge failed: card processor timeout",
     "log_body": "charge failed: card processor timeout after 3 retries"},
    {"id": "INC2-latency-spike", "service": "product-catalog", "from_s": -3 * 3600, "to_s": -150 * 60,
     "latency_factor": 6},
    {"id": "INC3-bad-release", "service": "cart", "from_s": -30 * 3600, "to_s": -26 * 3600, "error_pct": 8,
     "version": "3.1.0-r2", "status_message": "redis: connection pool exhausted",
     "log_body": "failed to load cart: redis: connection pool exhausted"},
]


def _c(tbl, name):
    """Single contiguous Array for a column (tables are combined once at load)."""
    col = tbl[name]
    return col.chunk(0) if col.num_chunks == 1 else pa.concat_arrays(col.chunks) if col.num_chunks else \
        pa.array([], type=col.type)


def _iso_to_ns(s):
    import datetime as dt
    return int(dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()) * NS


class Seed:
    def __init__(self, seed_dir):
        self.dir = seed_dir
        self.spans = pq.read_table(os.path.join(seed_dir, "seed_spans.parquet")).combine_chunks()
        logs = pq.read_table(os.path.join(seed_dir, "seed_logs.parquet")).combine_chunks()
        with open(os.path.join(seed_dir, "seed_meta.json")) as f:
            self.meta = json.load(f)
        with open(os.path.join(seed_dir, "seed_resources.json")) as f:
            self.resources = json.load(f)
        self.services = sorted(set(self.resources) | set(self.spans["service_name"].to_pylist())
                               | set(logs["service_name"].to_pylist()))
        self.svc_index = {s: i for i, s in enumerate(self.services)}
        unit = self.spans["unit"].to_numpy()
        self.n_units = int(unit.max()) + 1
        self.span_count = np.bincount(unit, minlength=self.n_units).astype(np.int64)
        self.span_start = np.concatenate([[0], np.cumsum(self.span_count)[:-1]]).astype(np.int64)
        self.span_svc = np.array([self.svc_index[s] for s in self.spans["service_name"].to_pylist()], dtype=np.int64)
        lu = logs["unit"].to_numpy()
        linked = lu >= 0
        self.logs_linked = logs.filter(pa.array(linked)).combine_chunks()
        self.logs_sa = logs.filter(pa.array(~linked)).combine_chunks()
        llu = self.logs_linked["unit"].to_numpy()
        self.log_count = np.bincount(llu, minlength=self.n_units).astype(np.int64)
        self.log_start = np.concatenate([[0], np.cumsum(self.log_count)[:-1]]).astype(np.int64)
        self.ll_svc = np.array([self.svc_index[s] for s in self.logs_linked["service_name"].to_pylist()], dtype=np.int64)
        self.sa_svc = np.array([self.svc_index[s] for s in self.logs_sa["service_name"].to_pylist()], dtype=np.int64)
        self.remap_span_keys = pa.array(self.meta.get("remap_span_keys", []), pa.string())
        self.remap_log_keys = pa.array(self.meta.get("remap_log_keys", []), pa.string())
        # promoted span attributes (first value of the key, may be null)
        attrs = _c(self.spans, "span_attributes")
        self.span_http_route = self._map_get(attrs, ["http.route", "url.path", "http.target"])
        sc = self._map_get(attrs, ["http.response.status_code", "http.status_code"])
        self.span_http_status = pc.cast(sc, pa.int32(), safe=False) if len(sc) else sc
        self.sha256 = {f: _sha_file(os.path.join(seed_dir, f)) for f in sorted(os.listdir(seed_dir))
                       if f.startswith("seed_")}

    @staticmethod
    def _map_get(m, keys):
        out = None
        for k in keys:
            v = pc.map_lookup(m, pa.scalar(k), "first")
            out = v if out is None else pc.coalesce(out, v)
        return out


def _sha_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


class Plan:
    """Everything a worker needs; built identically by every process from (seed_dir, tier, seed)."""

    def __init__(self, seed_dir, tier: Tier, seed: int):
        self.seed_obj = Seed(seed_dir)
        S = self.seed_obj
        self.tier, self.seed = tier, seed
        self.end_ns = _iso_to_ns(tier.end)
        self.start_ns = self.end_ns - tier.days * 86400 * NS
        self.window_s = tier.days * 86400
        mean_spans = float(S.span_count.mean())
        self.n_inst = int(math.ceil(tier.spans / mean_spans))
        self.k = {n: derive_key(seed, n) for n in
                  ("unit", "jit", "trace_hi", "trace_lo", "span", "pod", "node", "sess", "user", "inc", "sa", "sajit", "unit2", "jit2",
                   "attr", "cid")}
        self._diurnal()
        C = tier.chunk_instances
        self.n_chunks = (self.n_inst + C - 1) // C
        sc, lc = np.zeros(self.n_chunks, np.int64), np.zeros(self.n_chunks, np.int64)
        for c in range(self.n_chunks):
            u = self._units(np.arange(c * C, min((c + 1) * C, self.n_inst)))
            sc[c], lc[c] = S.span_count[u].sum(), S.log_count[u].sum()
        self.chunk_span_off = np.concatenate([[0], np.cumsum(sc)])
        self.chunk_log_off = np.concatenate([[0], np.cumsum(lc)])
        self.n_spans = int(self.chunk_span_off[-1])
        self.n_logs_linked = int(self.chunk_log_off[-1])
        # Remaining log volume: (a) standalone seed logs at their seed share, (b) logs of trace instances whose spans
        # are not kept (as with head/tail sampling): same per-trace log structure, fresh trace ids, no span rows.
        n_seed_logs = len(S.logs_linked) + len(S.logs_sa)
        sa_share = len(S.logs_sa) / n_seed_logs if n_seed_logs else 0.0
        self.n_logs_sa = int(round(tier.logs * sa_share)) if len(S.logs_sa) else 0
        rest = max(0, tier.logs - self.n_logs_linked - self.n_logs_sa)
        mean_logs = float(S.log_count.mean()) if S.log_count.sum() else 0.0
        self.n_inst2 = int(math.ceil(rest / mean_logs)) if mean_logs > 0 and rest > 0 else 0
        self.n_chunks2 = (self.n_inst2 + C - 1) // C
        lc2 = np.zeros(self.n_chunks2, np.int64)
        for c in range(self.n_chunks2):
            u = self._units(np.arange(c * C, min((c + 1) * C, self.n_inst2)), self.k["unit2"])
            lc2[c] = S.log_count[u].sum()
        self.chunk_log2_off = np.concatenate([[0], np.cumsum(lc2)])
        self.n_logs_extra = int(self.chunk_log2_off[-1])
        self.n_logs = self.n_logs_linked + self.n_logs_extra + self.n_logs_sa
        self._variants()
        self.incidents = INCIDENTS if tier.incidents else []

    # -- time --------------------------------------------------------------------------------------------------
    def _diurnal(self):
        grid = np.arange(0, self.window_s + 1, 60, dtype=np.float64)
        hour = ((self.start_ns // NS + grid) % 86400) / 3600.0
        rate = 1.0 + 0.5 * np.sin(2 * np.pi * (hour - 9.0) / 24.0)  # peak 15:00 UTC, trough 03:00 UTC
        cdf = np.concatenate([[0.0], np.cumsum((rate[1:] + rate[:-1]) * 0.5)])
        self.cdf_grid, self.cdf = grid, cdf / cdf[-1]

    def _times(self, idx, n, jkey):
        u = (idx.astype(np.float64) + unit_float(khash(jkey, idx))) / float(n)
        sec = np.interp(u, self.cdf, self.cdf_grid)
        return self.start_ns + (sec * 1e9).astype(np.int64)

    def _units(self, inst, key=None):
        k = self.k["unit"] if key is None else key
        return (khash(k, inst) % np.uint64(self.seed_obj.n_units)).astype(np.int64)

    # -- resources -----------------------------------------------------------------------------------------------
    def _variants(self):
        S, T = self.seed_obj, self.tier
        versions = ["3.1.0"] + sorted({i["version"] for i in INCIDENTS if "version" in i})
        self.versions = versions
        nv = len(versions)
        keys, vals, offs = [], [], [0]
        host, pod, ver = [], [], []
        for si, svc in enumerate(S.services):
            base = dict(S.resources.get(svc, {"service.name": svc}))
            for r in range(T.replicas):
                node = int(khash(self.k["node"], np.array([si]), np.array([r]))[0] % np.uint64(T.nodes))
                for vi, v in enumerate(versions):
                    rs = hashlib.blake2b(f"{self.seed}:{svc}:{v}".encode(), digest_size=4).hexdigest()[:8]
                    p = f"{svc}-{rs}-{hashlib.blake2b(f'{self.seed}:{svc}:{r}'.encode(), digest_size=3).hexdigest()}"
                    a = dict(base)
                    for k in [k for k in a if k.startswith(("container.", "process.pid", "host.", "os.", "service.instance"))]:
                        if k in ("host.arch", "os.type", "os.description"):
                            continue
                        del a[k]
                    a.update({"service.name": svc, "service.version": v, "service.namespace": "opentelemetry-demo",
                              "host.name": f"node-{node:03d}", "k8s.node.name": f"node-{node:03d}",
                              "k8s.namespace.name": "astronomy-shop", "k8s.pod.name": p,
                              "k8s.deployment.name": svc, "service.instance.id": p,
                              "deployment.environment.name": "bench"})
                    for k in sorted(a):
                        keys.append(k)
                        vals.append(str(a[k]))
                    offs.append(len(keys))
                    host.append(f"node-{node:03d}")
                    pod.append(p)
                    ver.append(v)
        self.var_res = pa.MapArray.from_arrays(pa.array(offs, pa.int32()), pa.array(keys), pa.array(vals))
        self.var_host, self.var_pod, self.var_ver = pa.array(host), pa.array(pod), pa.array(ver)
        self.nv = nv

    def variant(self, svc, inst, vi):
        r = (khash(self.k["pod"], inst, svc) % np.uint64(self.tier.replicas)).astype(np.int64)
        return (svc * self.tier.replicas + r) * self.nv + vi

    # -- incidents -----------------------------------------------------------------------------------------------
    def incident_masks(self, svc, inst, t_inst):
        """-> (version index per row, error flag per row, error message idx, latency factor, log body idx)."""
        S = self.seed_obj
        n = len(svc)
        vi = np.zeros(n, np.int64)
        err = np.full(n, -1, np.int64)
        lat = np.ones(n, np.float64)
        for ii, inc in enumerate(self.incidents):
            si = S.svc_index.get(inc["service"])
            if si is None:
                continue
            m = (svc == si) & (t_inst >= self.end_ns + inc["from_s"] * NS) & (t_inst < self.end_ns + inc["to_s"] * NS)
            if "version" in inc:
                vi[m] = self.versions.index(inc["version"])
            if "error_pct" in inc:
                hit = m & ((khash(self.k["inc"], inst, np.full(n, ii)) % np.uint64(100)) < np.uint64(inc["error_pct"]))
                err[hit] = ii
            if "latency_factor" in inc:
                lat[m] = inc["latency_factor"]
        return vi, err, lat

    # -- attribute remap --------------------------------------------------------------------------------------------
    def remap(self, m, inst, keys):
        if len(keys) == 0 or len(m) == 0:
            return m
        offs = m.offsets.to_numpy()
        mk, mv = m.keys, m.items
        base = offs[0]
        lens = np.diff(offs)
        row = np.repeat(np.arange(len(m)), lens)
        kidx = pc.fill_null(pc.index_in(mk, value_set=keys), -1).to_numpy().astype(np.int64)
        mask = kidx >= 0
        if not mask.any():
            return m
        rep = hex64(khash(self.k["attr"], inst[row[mask]], kidx[mask]))
        newv = pc.replace_with_mask(mv, pa.array(mask), rep)
        return pa.MapArray.from_arrays(pa.array(offs - base, pa.int32()), mk, newv)

    def ids(self, inst):
        g = inst // 4  # a session spans 4 consecutive trace instances
        sess = hex64(khash(self.k["sess"], g))
        z = unit_float(khash(self.k["user"], g))
        uid = np.floor(self.tier.users ** z).astype(np.int64) - 1  # log-uniform draw: heavy head, long tail
        user = pc.binary_join_element_wise(pa.array(np.full(len(g), "u"), pa.string()),
                                           pc.cast(pa.array(uid), pa.string()), "")
        return sess, user

    # -- chunks ----------------------------------------------------------------------------------------------------
    STREAM2 = 1 << 41  # instance-id base of the log-only (sampled-out) trace stream

    def chunk(self, c, signal, stream=1):
        S, C = self.seed_obj, self.tier.chunk_instances
        if stream == 1:
            inst = np.arange(c * C, min((c + 1) * C, self.n_inst), dtype=np.int64)
            u = self._units(inst)
            t_inst = self._times(inst, self.n_inst, self.k["jit"])
        else:
            local = np.arange(c * C, min((c + 1) * C, self.n_inst2), dtype=np.int64)
            u = self._units(local, self.k["unit2"])
            t_inst = self._times(local, self.n_inst2, self.k["jit2"])
            inst = local + self.STREAM2
        cnt = S.span_count[u] if signal == "spans" else S.log_count[u]
        start = S.span_start[u] if signal == "spans" else S.log_start[u]
        total = int(cnt.sum())
        rep = np.repeat(np.arange(len(inst)), cnt)
        within = np.arange(total) - np.repeat(np.cumsum(cnt) - cnt, cnt)
        sidx = np.repeat(start, cnt) + within
        rinst, rt = inst[rep], t_inst[rep]
        thi, tlo = khash(self.k["trace_hi"], rinst), khash(self.k["trace_lo"], rinst)
        sess, user = self.ids(rinst)
        if signal == "spans":
            src = S.spans
            svc = S.span_svc[sidx]
            vi, err, lat = self.incident_masks(svc, rinst, rt)
            var = self.variant(svc, rinst, vi)
            take = pa.array(sidx)
            local = src["local_idx"].to_numpy()[sidx]
            parent = src["parent_local"].to_numpy()[sidx]
            ts = rt + src["offset_ns"].to_numpy()[sidx]
            dur = (src["duration_ns"].to_numpy()[sidx] * lat).astype(np.int64)
            sid = hex64(khash(self.k["span"], rinst, local))
            pid = pc.if_else(pa.array(parent >= 0), hex64(khash(self.k["span"], rinst, np.maximum(parent, 0))), "")
            status = _c(src, "status_code").take(take)
            smsg = _c(src, "status_message").take(take)
            if (err >= 0).any():
                msgs = [i.get("status_message", "") for i in self.incidents]
                em = pa.array(err >= 0)
                status = pc.if_else(em, "Error", status)
                smsg = pc.if_else(em, pa.array([msgs[e] if e >= 0 else "" for e in err.tolist()]), smsg)
            attrs = self.remap(_c(src, "span_attributes").take(take), rinst, S.remap_span_keys)
            ev = _c(src, "events").take(take)
            ev = self._events(ev, ts)
            cols = {
                "timestamp": pa.array(ts, pa.timestamp("ns", tz="UTC")), "trace_id": hex128(thi, tlo),
                "span_id": sid, "parent_span_id": pid, "trace_state": _c(src, "trace_state").take(take),
                "span_name": _c(src, "span_name").take(take), "span_kind": _c(src, "span_kind").take(take),
                "service_name": pa.array(np.array(S.services, dtype=object)[svc], pa.string()),
                "service_version": self.var_ver.take(pa.array(var)), "host_name": self.var_host.take(pa.array(var)),
                "k8s_pod_name": self.var_pod.take(pa.array(var)), "session_id": sess, "user_id": user,
                "duration_ns": pa.array(dur), "status_code": status, "status_message": smsg,
                "http_route": S.span_http_route.take(take), "http_status_code": S.span_http_status.take(take),
                "scope_name": _c(src, "scope_name").take(take), "scope_version": _c(src, "scope_version").take(take),
                "resource_attributes": self.var_res.take(pa.array(var)), "span_attributes": attrs, "events": ev}
            return cols
        src = S.logs_linked
        svc = S.ll_svc[sidx]
        vi, err, lat = self.incident_masks(svc, rinst, rt)
        return self._log_cols(src, sidx, svc, rinst, rt + src["offset_ns"].to_numpy()[sidx], vi, err,
                              hex128(thi, tlo), src["span_local"].to_numpy()[sidx], sess, user)

    def _events(self, ev, span_ts):
        offs = ev.offsets.to_numpy()
        flat = ev.flatten()
        n_ev = len(flat)
        if n_ev == 0:
            return pa.ListArray.from_arrays(pa.array(offs - offs[0], pa.int32()),
                                            pa.array([], type=EVENT_OUT), type=pa.list_(EVENT_OUT))
        row = np.repeat(np.arange(len(ev)), np.diff(offs))
        t = span_ts[row] + flat.field("offset_ns").to_numpy()
        st = pa.StructArray.from_arrays([pa.array(t, pa.timestamp("ns", tz="UTC")), flat.field("name"),
                                         flat.field("attributes")], fields=list(EVENT_OUT))
        return pa.ListArray.from_arrays(pa.array(offs - offs[0], pa.int32()), st, type=pa.list_(EVENT_OUT))

    def _log_cols(self, src, sidx, svc, rinst, ts, vi, err, trace_ids, span_local, sess, user):
        S = self.seed_obj
        take = pa.array(sidx)
        var = self.variant(svc, rinst, vi)
        sev_t = _c(src, "severity_text").take(take)
        sev_n = _c(src, "severity_number").take(take)
        body = _c(src, "body").take(take)
        if (err >= 0).any():
            bodies = [i.get("log_body", "") for i in self.incidents]
            em = pa.array(err >= 0)
            sev_t = pc.if_else(em, "ERROR", sev_t)
            sev_n = pc.if_else(em, pa.scalar(17, pa.uint8()), sev_n)
            body = pc.if_else(em, pa.array([bodies[e] if e >= 0 else "" for e in err.tolist()]), body)
        if trace_ids is None:
            tid = pa.array([""] * len(sidx), pa.string())
            spid = tid
        else:
            tid = trace_ids
            spid = pc.if_else(pa.array(span_local >= 0), hex64(khash(self.k["span"], rinst, np.maximum(span_local, 0))), "")
        attrs = self.remap(_c(src, "log_attributes").take(take), rinst, S.remap_log_keys)
        return {
            "timestamp": pa.array(ts, pa.timestamp("ns", tz="UTC")),
            "observed_timestamp": pa.array(ts + src["observed_delta_ns"].to_numpy()[sidx], pa.timestamp("ns", tz="UTC")),
            "trace_id": tid, "span_id": spid, "trace_flags": _c(src, "trace_flags").take(take),
            "severity_text": sev_t, "severity_number": sev_n,
            "service_name": pa.array(np.array(S.services, dtype=object)[svc], pa.string()),
            "service_version": self.var_ver.take(pa.array(var)), "host_name": self.var_host.take(pa.array(var)),
            "k8s_namespace_name": pa.array(["astronomy-shop"] * len(sidx), pa.string()),
            "k8s_pod_name": self.var_pod.take(pa.array(var)), "session_id": sess, "user_id": user, "body": body,
            "scope_name": _c(src, "scope_name").take(take), "scope_version": _c(src, "scope_version").take(take),
            "resource_attributes": self.var_res.take(pa.array(var)), "log_attributes": attrs}

    def standalone(self, a, b):
        """Standalone log rows with standalone index in [a, b)."""
        S = self.seed_obj
        j = np.arange(a, b, dtype=np.int64)
        sidx = (khash(self.k["sa"], j) % np.uint64(len(S.logs_sa))).astype(np.int64)
        ts = self._times(j, self.n_logs_sa, self.k["sajit"])
        svc = S.sa_svc[sidx]
        inst = j + (1 << 40)  # disjoint from trace instances for pod/session draws
        vi, err, _ = self.incident_masks(svc, inst, ts)
        err[:] = -1  # incidents act on traced requests only
        sess, user = self.ids(inst)
        cols = self._log_cols(S.logs_sa, sidx, svc, inst, ts, vi, err, None, None, sess, user)
        cols["session_id"] = pa.array([""] * len(j), pa.string())
        cols["user_id"] = pa.array([""] * len(j), pa.string())
        return cols

    # -- files -----------------------------------------------------------------------------------------------------
    def n_rows(self, signal):
        return self.n_spans if signal == "spans" else self.n_logs

    def files(self, signal):
        R = self.tier.rows_per_file
        return (self.n_rows(signal) + R - 1) // R

    def file_table(self, signal, f):
        R = self.tier.rows_per_file
        a, b = f * R, min((f + 1) * R, self.n_rows(signal))
        parts = []

        def chunked(off, base, stream):
            n = int(off[-1])
            lo_, hi_ = max(a - base, 0), min(b - base, n)
            if hi_ <= lo_:
                return
            c0 = int(np.searchsorted(off, lo_, side="right") - 1)
            c1 = int(np.searchsorted(off, hi_, side="left"))
            for c in range(c0, max(c1, c0 + 1)):
                cols = self.chunk(c, signal, stream)
                lo, hi = max(lo_, off[c]) - off[c], min(hi_, off[c + 1]) - off[c]
                if hi > lo:
                    parts.append({k: v.slice(lo, hi - lo) for k, v in cols.items()})

        if signal == "spans":
            chunked(self.chunk_span_off, 0, 1)
        else:
            chunked(self.chunk_log_off, 0, 1)
            chunked(self.chunk_log2_off, self.n_logs_linked, 2)
            base = self.n_logs_linked + self.n_logs_extra
            if b > base:
                parts.append(self.standalone(max(a, base) - base, b - base))
        schema = SPANS_SCHEMA if signal == "spans" else LOGS_SCHEMA
        names = [f.name for f in schema if f.name != "row_id"]
        arrays = [pa.array(np.arange(a, b, dtype=np.uint64))]
        for nm in names:
            col = pa.concat_arrays([p[nm] if isinstance(p[nm], pa.Array) else p[nm].combine_chunks() for p in parts])
            arrays.append(col.cast(schema.field(nm).type) if col.type != schema.field(nm).type else col)
        return pa.Table.from_arrays(arrays, schema=schema)


_PLAN = None


def _init(seed_dir, tier, seed):
    global _PLAN
    _PLAN = Plan(seed_dir, tier, seed)


def _work(job):
    signal, f, out_dir = job
    t = _PLAN.file_table(signal, f)
    rel = f"{signal}/part-{f:06d}.parquet"
    path = os.path.join(out_dir, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    pq.write_table(t, path, compression="zstd", compression_level=3, row_group_size=262144,
                   use_dictionary=True, write_statistics=True, store_schema=True)
    return {"path": rel, "signal": signal, "rows": t.num_rows, "row_id_first": int(t["row_id"][0].as_py()),
            "row_id_last": int(t["row_id"][-1].as_py()), "bytes": os.path.getsize(path), "sha256": _sha_file(path)}


def generate(seed_dir, out_dir, tier_name="S", seed=42, workers=1, overrides=None):
    tier = Tier(**{**asdict(TIERS[tier_name]), **(overrides or {})})
    t0 = time.time()
    plan = Plan(seed_dir, tier, seed)
    jobs = [(s, f, out_dir) for s in ("logs", "spans") for f in range(plan.files(s))]
    if workers <= 1:
        global _PLAN
        _PLAN = plan
        results = [_work(j) for j in jobs]
    else:
        with get_context("spawn").Pool(workers, initializer=_init, initargs=(seed_dir, tier, seed)) as pool:
            results = pool.map(_work, jobs, chunksize=1)
    wall = time.time() - t0
    manifest = {
        "generator": "obgen", "version": __version__, "pyarrow": pa.__version__, "tier": asdict(tier),
        "seed": seed, "window": {"start_ns": plan.start_ns, "end_ns": plan.end_ns, "end": tier.end},
        "rows": {"logs": plan.n_logs, "logs_linked": plan.n_logs_linked, "logs_unsampled_traces": plan.n_logs_extra,
                 "logs_standalone": plan.n_logs_sa,
                 "spans": plan.n_spans, "trace_instances": plan.n_inst},
        "incidents": plan.incidents, "seed_sha256": plan.seed_obj.sha256,
        "checksums": checksums(out_dir, results),
        "files": sorted(results, key=lambda r: r["path"]),
    }
    with open(os.path.join(out_dir, "manifest.json"), "w") as f:
        json.dump(manifest, f, indent=1, sort_keys=True)
    return manifest, wall


def checksums(out_dir, results):
    """Engine-portable content checksums (see docs/pilot): count, sum(row_id % P), sum((row_id*7919) % P),
    plus sum(duration_ns % P) for spans and sum(char_length(body)) for logs. P = 1000003."""
    P = 1000003
    out = {}
    for sig in ("logs", "spans"):
        c = s1 = s2 = s3 = 0
        for r in results:
            if r["signal"] != sig:
                continue
            cols = ["row_id", "duration_ns"] if sig == "spans" else ["row_id", "body"]
            t = pq.read_table(os.path.join(out_dir, r["path"]), columns=cols)
            rid = t["row_id"].to_numpy().astype(np.int64)
            c += len(rid)
            s1 += int((rid % P).sum())
            s2 += int(((rid * 7919) % P).sum())
            if sig == "spans":
                s3 += int((t["duration_ns"].to_numpy() % P).sum())
            else:
                s3 += int(pc.sum(pc.utf8_length(t["body"])).as_py() or 0)
        out[sig] = {"count": c, "sum_rid_mod_p": s1, "sum_rid7919_mod_p": s2,
                    ("sum_duration_mod_p" if sig == "spans" else "sum_body_chars"): s3}
    return out
