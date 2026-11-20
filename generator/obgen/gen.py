# SPDX-License-Identifier: Apache-2.0
"""Deterministic amplification of a seed into canonical Parquet (logs, spans), rows in time order.

Determinism guarantee: the bytes of every output file depend only on (seed tables, tier parameters, seed integer,
obgen version, pyarrow version), never on the number of workers:
  * every random draw is a keyed hash of a global identity (instance id, seed row, copy number), never a stateful RNG;
  * the time axis is cut into fixed slices (from the diurnal CDF, so each holds about rows_per_file/slices_per_file
    rows). A slice is a pure function of its bounds: it regenerates every trace instance whose rows can fall inside it,
    keeps the rows that do, and sorts them by (timestamp, stream, instance, seed row, copy);
  * a counting pass gives the rows per slice, hence each row's global position (`row_id`); file f holds rows
    [f*R, (f+1)*R) and is assembled from the slices that overlap it.
Logs carry whole-millisecond timestamps; spans keep nanoseconds.
"""
import hashlib
import json
import math
import os
import time
from dataclasses import asdict, dataclass
from multiprocessing import get_context

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from . import __version__
from . import attrtypes
from . import formats as F
from .mix import derive_key, hex64, hex128, khash, unit_float

NS = 10**9
MS = 10**6
P = 1000003
LO_T, HI_T = -(2**62), 2**62
MAPT = pa.map_(pa.string(), pa.string())
EVENT_OUT = pa.struct([("time", pa.timestamp("ns", tz="UTC")), ("name", pa.string()), ("attributes", MAPT)])
WRITER_OPTS = dict(compression="zstd", compression_level=3, use_dictionary=True, write_statistics=True,
                   store_schema=True)
ROW_GROUP = 262144

LOGS_SCHEMA = pa.schema([
    ("row_id", pa.uint64()), ("timestamp", pa.timestamp("ns", tz="UTC")),
    ("observed_timestamp", pa.timestamp("ns", tz="UTC")), ("trace_id", pa.string()), ("span_id", pa.string()),
    ("trace_flags", pa.uint8()), ("severity_text", pa.string()), ("severity_number", pa.uint8()),
    ("service_name", pa.string()), ("service_version", pa.string()), ("host_name", pa.string()),
    ("k8s_namespace_name", pa.string()), ("k8s_pod_name", pa.string()), ("session_id", pa.string()),
    ("user_id", pa.string()), ("cluster_region", pa.string()), ("logtype", pa.string()), ("http_status", pa.string()),
    ("body", pa.string()), ("scope_name", pa.string()), ("scope_version", pa.string()),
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


# resource attributes copied from the seed capture describe the capture host, not the generated fleet
CAPTURE_HOST_PREFIXES = ("container.", "process.pid", "process.creation.", "host.", "os.", "service.instance")
KEEP_FROM_CAPTURE = ("host.arch", "os.type")
PLACEHOLDERS = {"cloud.account.id": "000000000000",          # already set by `obgen seed` (scrub.py); kept as a guard
                "os.description": "Linux"}


def sanitize_resource(res: dict) -> dict:
    """A seed service's resource attributes without capture-host identity: host, container, process start and
    instance keys are dropped (the generator sets its own host, pod and instance), the account id and the OS
    description are replaced by fixed placeholders."""
    out = {}
    for k, v in res.items():
        if k.startswith(CAPTURE_HOST_PREFIXES) and k not in KEEP_FROM_CAPTURE and k not in PLACEHOLDERS:
            continue
        out[k] = PLACEHOLDERS.get(k, v)
    return out


@dataclass
class Tier:
    name: str
    spans: int                      # target span rows (actual is the sum over whole traces)
    logs: int                       # target log rows
    end: str = "2026-01-08T00:00:00Z"
    days: int = 7
    replicas: int = 8               # pods per service at any moment
    nodes: int = 24                 # hosts
    users: int = 200000             # user population (log-uniform draw)
    rows_per_file: int = 1_000_000
    slices_per_file: int = 16       # time slices per file worth of rows (memory per worker ~ one slice)
    incidents: bool = True
    pod_life_median_h: float = 8.0  # pod lifetime, log-normal
    pod_life_sigma: float = 0.6
    frontend_access_share: float = 0.3
    status_mix_share: float = 0.122  # share of access lines whose status is drawn from formats.STATUS_MIX


# D-123: XS 10M, S 100M and M 1B rows per signal. XS and S are built under datasets/v4/ (their v3 builds, 100k and 10M,
# stay readable under datasets/v3/ for the runs that used them); M is unchanged and stays under datasets/v3/.
TIERS = {
    "XS": Tier("XS", 10_000_000, 10_000_000),
    "S": Tier("S", 100_000_000, 100_000_000, replicas=16, nodes=48, users=1_000_000),
    "M": Tier("M", 1_000_000_000, 1_000_000_000, replicas=32, nodes=96, users=5_000_000, rows_per_file=10_000_000),
    # the G-15 template re-test sample (from the 50-user seed): the v3 XS shape, kept so its pinned manifest is unchanged
    "XS-sortbug-repro": Tier("XS", 100_000, 100_000, rows_per_file=100_000, replicas=4, nodes=8, users=5000),
}

# Scripted incidents, relative to the fixed window end E (seconds). Service names are the demo's.
INCIDENTS = [
    {"id": "INC1-error-burst", "service": "payment", "from_s": -50 * 60, "to_s": -35 * 60, "error_pct": 40,
     "status_message": "charge failed: card processor timeout",
     "log_body": "charge failed: card processor timeout after 3 retries"},
    {"id": "INC2-latency-spike", "service": "product-catalog", "from_s": -3 * 3600, "to_s": -150 * 60,
     "latency_factor": 6, "note": "ancestors of a stretched span are stretched by the largest child delta"},
    {"id": "INC3-bad-release", "service": "cart", "from_s": -30 * 3600, "to_s": -26 * 3600, "error_pct": 8,
     "version": "3.1.0-r2", "status_message": "redis: connection pool exhausted",
     "log_body": "failed to load cart: redis: connection pool exhausted"},
    {"id": "INC4-crash-loop", "service": "recommendation", "replica": 1, "silent_from_s": -100 * 60,
     "from_s": -90 * 60, "to_s": -70 * 60, "log_rate_factor": 5, "restart_every_s": 120, "copy_step_ms": 7,
     "log_body": "worker exited with code 137 (OOMKilled), restarting grpc server",
     "note": "one pod's logs stop for 10 min, then it logs at 5x its rate and gets a new pod name every restart"},
    {"id": "INC5-noisy-debug", "service": "currency", "from_s": -8 * 3600, "to_s": -6 * 3600,
     "extra_logs_per_log": 4, "copy_step_ms": 3, "log_body": "rate cache lookup missed, fetching from upstream",
     "note": "debug logging left on: 4 extra DEBUG records per log record"},
]
SEV_DEBUG, SEV_ERROR = 5, 17


def _c(tbl, name):
    col = tbl[name]
    return col.chunk(0) if col.num_chunks == 1 else pa.concat_arrays(col.chunks) if col.num_chunks else \
        pa.array([], type=col.type)


def _iso_to_ns(s):
    import datetime as dt
    return int(dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()) * NS


def _sha_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _cat(arrs, typ=None):
    arrs = [a for a in arrs if a is not None]
    if not arrs:
        return pa.array([], type=typ or pa.string())
    return pa.concat_arrays([a.combine_chunks() if isinstance(a, pa.ChunkedArray) else a for a in arrs])


def _s(n, v):
    return pa.array(np.full(n, v, dtype=object), pa.string())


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
        self.span_off = self.spans["offset_ns"].to_numpy().astype(np.int64)
        self.span_dur = self.spans["duration_ns"].to_numpy().astype(np.int64)
        self.span_local = self.spans["local_idx"].to_numpy().astype(np.int64)
        self.span_parent = self.spans["parent_local"].to_numpy().astype(np.int64)
        lu = logs["unit"].to_numpy()
        linked = lu >= 0
        self.logs_linked = logs.filter(pa.array(linked)).combine_chunks()
        self.logs_sa = logs.filter(pa.array(~linked)).combine_chunks()
        llu = self.logs_linked["unit"].to_numpy()
        self.log_count = np.bincount(llu, minlength=self.n_units).astype(np.int64)
        self.log_start = np.concatenate([[0], np.cumsum(self.log_count)[:-1]]).astype(np.int64)
        self.ll_svc = np.array([self.svc_index[s] for s in self.logs_linked["service_name"].to_pylist()], dtype=np.int64)
        self.sa_svc = np.array([self.svc_index[s] for s in self.logs_sa["service_name"].to_pylist()], dtype=np.int64)
        self.ll_off = self.logs_linked["offset_ns"].to_numpy().astype(np.int64)
        self.ll_unit = llu.astype(np.int64)
        self.remap_span_keys = pa.array(self.meta.get("remap_span_keys", []), pa.string())
        self.remap_log_keys = pa.array(self.meta.get("remap_log_keys", []), pa.string())
        # D-164: the seed's type table (None for a seed without one); a remapped key keeps its type
        self.types = attrtypes.load(seed_dir)
        self.remap_span_types = [attrtypes.of(self.types, "span_attributes").get(k, "string")
                                 for k in self.remap_span_keys.to_pylist()]
        self.remap_log_types = [attrtypes.of(self.types, "log_attributes").get(k, "string")
                                for k in self.remap_log_keys.to_pylist()]
        attrs = _c(self.spans, "span_attributes")
        self.span_http_route = self._map_get(attrs, ["http.route", "url.path", "http.target"])
        sc = self._map_get(attrs, ["http.response.status_code", "http.status_code"])
        self.span_http_status = pc.cast(sc, pa.int32(), safe=False) if len(sc) else sc
        self.span_method = self._map_get(attrs, ["http.request.method", "http.method"])
        self.span_path = self._map_get(attrs, ["url.path", "http.target", "http.route"])
        self.sha256 = {f: _sha_file(os.path.join(seed_dir, f)) for f in sorted(os.listdir(seed_dir))
                       if f.startswith("seed_")}

    @staticmethod
    def _map_get(m, keys):
        out = None
        for k in keys:
            v = pc.map_lookup(m, pa.scalar(k), "first")
            out = v if out is None else pc.coalesce(out, v)
        return out


class Plan:
    """Everything a worker needs; built identically by every process from (seed_dir, tier, seed)."""
    STREAM2 = 1 << 41  # instance-id base of the log-only (sampled-out) trace stream
    STREAM3 = 1 << 40  # instance-id base of standalone logs

    def __init__(self, seed_dir, tier: Tier, seed: int):
        self.seed_obj = Seed(seed_dir)
        S = self.seed_obj
        self.tier, self.seed = tier, seed
        self.end_ns = _iso_to_ns(tier.end)
        self.start_ns = self.end_ns - tier.days * 86400 * NS
        self.window_s = tier.days * 86400
        self.k = {n: derive_key(seed, n) for n in
                  ("unit", "jit", "trace_hi", "trace_lo", "span", "pod", "node", "sess", "user", "inc", "sa", "sajit",
                   "unit2", "jit2", "attr", "life", "region", "fmt", "status", "status2", "ua", "ip", "req", "bytes",
                   "dbg", "rxd") + tuple(f"plant{i}" for i in range(16))}
        self._diurnal()
        self.n_inst = int(math.ceil(tier.spans / float(S.span_count.mean())))
        n_seed_logs = len(S.logs_linked) + len(S.logs_sa)
        sa_share = len(S.logs_sa) / n_seed_logs if n_seed_logs else 0.0
        self.n_logs_sa = int(round(tier.logs * sa_share)) if len(S.logs_sa) else 0
        mean_logs = float(S.log_count.mean()) if S.log_count.sum() else 0.0
        exp_linked = self.n_inst * mean_logs
        rest = max(0.0, tier.logs - exp_linked - self.n_logs_sa)
        self.n_inst2 = int(math.ceil(rest / mean_logs)) if mean_logs > 0 and rest > 0 else 0
        self.incidents = INCIDENTS if tier.incidents else []
        self.inc = {i["id"].split("-")[0]: i for i in self.incidents}
        # offsets bound the instance range a time slice must regenerate (logs may precede their trace start)
        self.span_off_lo = int(S.span_off.min()) if len(S.span_off) else 0
        self.span_off_hi = int(S.span_off.max()) if len(S.span_off) else 0
        self.log_off_lo = min(0, int(S.ll_off.min())) if len(S.ll_off) else 0
        self.log_off_hi = max(0, int(S.ll_off.max())) if len(S.ll_off) else 0
        self.margin_ns = NS  # copies (<= 5 x 7 ms) and millisecond truncation
        self._formats()
        self._variants()
        self._slices()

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

    def _frac(self, t_ns):
        sec = (float(min(max(t_ns, self.start_ns - NS), self.end_ns + NS)) - self.start_ns) / 1e9
        return float(np.interp(sec, self.cdf_grid, self.cdf))

    def _inst_range(self, n, a_ns, b_ns):
        """Instance indices i in [lo, hi) whose start time can lie in [a_ns, b_ns)."""
        if n == 0 or b_ns <= a_ns:
            return 0, 0
        lo = 0 if a_ns <= self.start_ns else max(0, int(math.floor(n * self._frac(a_ns))) - 2)
        hi = n if b_ns >= self.end_ns else min(n, int(math.ceil(n * self._frac(b_ns))) + 2)
        return lo, max(lo, hi)

    def _units(self, inst, key=None):
        k = self.k["unit"] if key is None else key
        return (khash(k, inst) % np.uint64(self.seed_obj.n_units)).astype(np.int64)

    def _slices(self):
        T = self.tier
        exp = {"spans": self.n_inst * float(self.seed_obj.span_count.mean()), "logs": float(T.logs)}
        self.bounds = {}
        for sig, e in exp.items():
            K = max(1, int(math.ceil(T.slices_per_file * e / T.rows_per_file)))
            inner = [self.start_ns + int(np.interp(k / K, self.cdf, self.cdf_grid) * 1e9) for k in range(1, K)]
            self.bounds[sig] = np.array([LO_T] + inner + [HI_T], dtype=np.int64)

    # -- formats and attributes ------------------------------------------------------------------------------------
    def _formats(self):
        S, T = self.seed_obj, self.tier
        ns = len(S.services)
        self.svc_fmt = np.full(ns, F.PLAIN, np.int64)
        self.svc_access_share = np.zeros(ns)
        for s in F.ACCESS_SERVICES:
            if s in S.svc_index:
                self.svc_fmt[S.svc_index[s]] = F.ACCESS
                self.svc_access_share[S.svc_index[s]] = 1.0 if s == "frontend-proxy" else T.frontend_access_share
        for s in F.JSON_LEVEL_SERVICES:
            if s in S.svc_index:
                self.svc_fmt[S.svc_index[s]] = F.JSON_LEVEL
        self.svc_logger = [""] * ns
        for s, lg in F.JSON_LOGLEVEL_SERVICES.items():
            if s in S.svc_index:
                self.svc_fmt[S.svc_index[s]] = F.JSON_LOGLEVEL
                self.svc_logger[S.svc_index[s]] = lg
        self.svc_ns = pa.array([F.NAMESPACE_OF.get(s, F.DEFAULT_NAMESPACE) for s in S.services], pa.string())
        self.svc_logtype = pa.array([F.LOGTYPE_OF.get(s, F.DEFAULT_LOGTYPE) for s in S.services], pa.string())
        self.svc_names = pa.array(S.services, pa.string())
        self.svc_logger_arr = pa.array(self.svc_logger, pa.string())
        # messages: seed rows (linked, then standalone), then incident messages
        raw = [F.sanitize(b) for b in _c(S.logs_linked, "body").to_pylist()] + \
              [F.sanitize(b) for b in _c(S.logs_sa, "body").to_pylist()]
        self.n_ll = len(S.logs_linked)
        self.inc_msg = {}
        for key in ("INC1", "INC3", "INC4", "INC5"):
            if key in self.inc:
                self.inc_msg[key] = len(raw)
                raw.append(F.sanitize(self.inc[key]["log_body"]))
        self.msg_raw = pa.array(raw, pa.string())
        self.msg_esc = pa.array([F.json_escape(m) for m in raw], pa.string())
        corpus = "\n".join(m.lower() for m in raw)
        # request fields per seed log row (envoy line of the seed, else the root span of its trace)
        root_rows = np.nonzero(S.span_parent < 0)[0]
        unit_root = np.full(S.n_units, -1, np.int64)
        unit_root[self.seed_obj.spans["unit"].to_numpy()[root_rows]] = root_rows
        meth_s, path_s = S.span_method.to_pylist(), S.span_path.to_pylist()
        st_s = S.span_http_status.to_pylist()
        units_ll = list(S.ll_unit) + [-1] * len(S.logs_sa)
        bodies = _c(S.logs_linked, "body").to_pylist() + _c(S.logs_sa, "body").to_pylist()
        rm, rp, rs, rb, rd = [], [], [], [], []
        for i, b in enumerate(bodies):
            e = F.parse_envoy(b)
            if e is None:
                u = units_ll[i]
                if u < 0:  # standalone: request of a hashed trace unit
                    u = int(khash(self.k["req"], np.array([i]))[0] % np.uint64(S.n_units))
                r = int(unit_root[u])
                if r < 0:
                    r = int(S.span_start[u])
                e = ((meth_s[r] or "GET"), F.clean_uri(path_s[r] or "/"), int(st_s[r] or 200),
                     -1, int(S.span_dur[r] // MS))
            rm.append(e[0].upper().encode("ascii", "replace").decode()[:10] or "GET")
            rp.append(e[1])
            rs.append(e[2])
            rb.append(e[3])
            rd.append(e[4])
        self.req_method = pa.array(rm, pa.string())
        self.req_path = pa.array(rp, pa.string())
        self.req_status = np.array(rs, np.int64)
        self.req_bytes = np.array(rb, np.int64)
        self.req_dur = np.array(rd, np.int64)
        self.ua_pool = pa.array(F.user_agents(self.seed), pa.string())
        corpus += "\n" + "\n".join(u.lower() for u in self.ua_pool.to_pylist()) + "\n" + "\n".join(rp).lower()
        self.planted = F.Planted(self.seed, corpus)
        self.plant_str = pa.array([""] + [" " + s for s in self.planted.strings], pa.string())
        mix = F.STATUS_MIX
        w = np.array([p for _, p in mix], np.float64)
        self.mix_codes = np.array([c for c, _ in mix], np.int64)
        self.mix_cdf = np.cumsum(w) / w.sum()
        self.level_by_sev = pa.array([F.level_of(i) for i in range(256)], pa.string())

    # -- pods ----------------------------------------------------------------------------------------------------
    OFF_S = 1 << 21   # boundary seconds are stored relative to start - OFF_S
    BIG = 1 << 23

    def _variants(self):
        S, T = self.seed_obj, self.tier
        versions = ["3.1.0"] + sorted({i["version"] for i in self.incidents if "version" in i})
        self.versions, self.nv = versions, len(versions)
        R = T.replicas
        ns = len(S.services)
        n_slots = ns * R
        crash = self.inc.get("INC4")
        self.crash_slot = -1
        if crash and crash["service"] in S.svc_index:
            self.crash_slot = S.svc_index[crash["service"]] * R + min(crash.get("replica", 0), R - 1)
        med = T.pod_life_median_h * 3600.0
        horizon = self.window_s + 2 * 86400
        keys, slot_first, gen_base, gen_count = [], np.zeros(n_slots, np.int64), np.zeros(n_slots, np.int64), []
        total_g = 0
        for slot in range(n_slots):
            slot_first[slot] = len(keys)
            gen_base[slot] = total_g
            keys.append(slot * self.BIG)  # sentinel: generation 0 starts before any time
            j = 0

            def life(j):
                h = khash(self.k["life"], np.array([slot]), np.array([j]), np.array([0]))
                h2 = khash(self.k["life"], np.array([slot]), np.array([j]), np.array([1]))
                u1 = max(unit_float(h)[0], 1e-12)
                u2 = unit_float(h2)[0]
                z = math.sqrt(-2.0 * math.log(u1)) * math.cos(2 * math.pi * u2)
                return med * math.exp(T.pod_life_sigma * z)
            t = -unit_float(khash(self.k["life"], np.array([slot]), np.array([-1]), np.array([2])))[0] * life(0)
            bset = []
            while True:
                t += life(j + 1)
                j += 1
                if t > horizon:
                    break
                bset.append(t)
            if slot == self.crash_slot:
                e = self.window_s
                s0, s1, step = e + crash["from_s"], e + crash["to_s"], crash["restart_every_s"]
                bset += [float(x) for x in np.arange(s0, s1 + 1e-9, step)]
            bset = sorted(set(int(math.floor(b)) for b in bset if -self.OFF_S < b < horizon))
            keys += [slot * self.BIG + self.OFF_S + b for b in bset]
            g = len(bset) + 1
            gen_count.append(g)
            total_g += g
        self.bnd_keys = np.array(keys, np.int64)
        self.slot_first, self.gen_base = slot_first, gen_base
        # variant tables: (slot, generation, version) -> pod, host, region, resource map
        keys_l, vals_l, offs = [], [], [0]
        host, pod, ver, region = [], [], [], []
        for slot in range(n_slots):
            si, r = divmod(slot, R)
            svc = S.services[si]
            reg_u = unit_float(khash(self.k["region"], np.array([slot])))[0] * 100.0
            acc, reg = 0, F.REGIONS[-1][0]
            for name, wgt in F.REGIONS:
                acc += wgt
                if reg_u < acc:
                    reg = name
                    break
            base = sanitize_resource(S.resources.get(svc, {"service.name": svc}))
            for g in range(gen_count[slot]):
                node = int(khash(self.k["node"], np.array([slot]), np.array([g]))[0] % np.uint64(T.nodes))
                sfx = _b36(hashlib.blake2b(f"{self.seed}:pod:{slot}:{g}".encode(), digest_size=8).digest(), 5)
                for v in versions:
                    rs = _b36(hashlib.blake2b(f"{self.seed}:{svc}:{v}".encode(), digest_size=8).digest(), 10)
                    p = f"{svc}-{rs}-{sfx}"
                    a = dict(base)
                    a.update({"service.name": svc, "service.version": v, "service.namespace": "opentelemetry-demo",
                              "host.name": f"node-{node:03d}", "k8s.node.name": f"node-{node:03d}",
                              "k8s.namespace.name": F.NAMESPACE_OF.get(svc, F.DEFAULT_NAMESPACE), "k8s.pod.name": p,
                              "k8s.deployment.name": svc, "service.instance.id": p, "cloud.region": reg,
                              "k8s.cluster.name": f"shop-{reg}", "deployment.environment.name": "bench"})
                    if "cloud.availability_zone" in a:      # consistent with the generated region
                        a["cloud.availability_zone"] = f"{reg}a"
                    for k in sorted(a):
                        keys_l.append(k)
                        vals_l.append(str(a[k]))
                    offs.append(len(keys_l))
                    host.append(f"node-{node:03d}")
                    pod.append(p)
                    ver.append(v)
                    region.append(reg)
        self.var_res = pa.MapArray.from_arrays(pa.array(offs, pa.int32()), pa.array(keys_l), pa.array(vals_l))
        self.var_host, self.var_pod = pa.array(host), pa.array(pod)
        self.var_ver, self.var_region = pa.array(ver), pa.array(region)
        self.n_pods_total = int(total_g)

    def slot_of(self, svc, inst):
        u = unit_float(khash(self.k["pod"], inst, svc))
        R = self.tier.replicas
        r = np.minimum((R * u * u).astype(np.int64), R - 1)   # skewed: replica 0 takes 1/sqrt(R) of the traffic
        return svc * R + r

    def gen_of(self, slot, ts):
        rel = np.clip((ts - self.start_ns) // NS + self.OFF_S, 1, self.BIG - 1)
        return np.searchsorted(self.bnd_keys, slot * self.BIG + rel, side="right") - 1 - self.slot_first[slot]

    def variant(self, slot, ts, vi):
        return (self.gen_base[slot] + self.gen_of(slot, ts)) * self.nv + vi

    # -- incidents -----------------------------------------------------------------------------------------------
    def incident_masks(self, svc, inst, t_inst):
        """-> (version index per row, error incident index or -1, latency factor)."""
        S = self.seed_obj
        n = len(svc)
        vi = np.zeros(n, np.int64)
        err = np.full(n, -1, np.int64)
        lat = np.ones(n, np.float64)
        for ii, inc in enumerate(self.incidents):
            if not any(k in inc for k in ("version", "error_pct", "latency_factor")):
                continue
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

    def remap(self, m, inst, keys, types=None):
        """Per-instance values for the identifier-like keys: a hex string, or for a key typed int a decimal number
        and for a key typed double a number with two decimals (D-164), so the value keeps its key's type. With a
        seed type table, a port key (`attrtypes.is_port`) gets a port in 1024..65535: it stays a valid port and
        varies per instance as the other remapped keys do. A seed without a type table (v3 and older) keeps the hex
        value for every key, port keys included, so its datasets stay byte for byte as they were."""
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
        h = khash(self.k["attr"], inst[row[mask]], kidx[mask])
        rep = hex64(h)
        kt = np.array([t for t in (types or [])] or ["string"] * len(keys), dtype=object)[kidx[mask]]
        typed = self.seed_obj.types is not None
        kp = np.array([typed and attrtypes.is_port(k) for k in keys.to_pylist()], dtype=bool)[kidx[mask]]
        for t, num in (("int", lambda x: pa.array((x % np.uint64(10**9)).astype(np.int64))),
                       ("double", lambda x: pa.array((x % np.uint64(10**8)).astype(np.int64) / 100.0)),
                       ("port", lambda x: pa.array((x % np.uint64(65536 - 1024)).astype(np.int64) + 1024))):
            tm = kp if t == "port" else (kt == t) & ~kp
            if tm.any():
                rep = pc.if_else(pa.array(tm), pc.cast(num(h), pa.string()), rep)
        newv = pc.replace_with_mask(mv, pa.array(mask), rep)
        return pa.MapArray.from_arrays(pa.array(offs - base, pa.int32()), mk, newv)

    def ids(self, inst):
        g = inst // 4  # a session spans 4 consecutive trace instances
        sess = hex64(khash(self.k["sess"], g))
        z = unit_float(khash(self.k["user"], g))
        uid = np.floor(self.tier.users ** z).astype(np.int64) - 1  # log-uniform draw: heavy head, long tail
        user = pc.binary_join_element_wise(_s(len(g), "u"), pc.cast(pa.array(uid), pa.string()), "")
        return sess, user, uid

    # -- skeletons: numeric rows of one time slice -----------------------------------------------------------------
    def _expand(self, inst, t_inst, units, count, start):
        cnt = count[units]
        total = int(cnt.sum())
        rep = np.repeat(np.arange(len(inst)), cnt)
        beg = np.cumsum(cnt) - cnt
        within = np.arange(total) - beg[rep]
        sidx = start[units][rep] + within
        return rep, beg, within, sidx

    def spans_skeleton(self, a, b):
        S = self.seed_obj
        lo, hi = self._inst_range(self.n_inst, a - self.span_off_hi, b - self.span_off_lo)
        inst = np.arange(lo, hi, dtype=np.int64)
        t_inst = self._times(inst, self.n_inst, self.k["jit"])
        rep, beg, within, sidx = self._expand(inst, t_inst, self._units(inst), S.span_count, S.span_start)
        rinst, rt = inst[rep], t_inst[rep]
        ts = rt + S.span_off[sidx]
        svc = S.span_svc[sidx]
        vi, err, lat = self.incident_masks(svc, rinst, rt)
        dur = S.span_dur[sidx].copy()
        if (lat != 1.0).any():
            dur = self._stretch(dur, lat, beg[rep], S.span_parent[sidx])
        keep = (ts >= a) & (ts < b)
        sk = {"rinst": rinst[keep], "sidx": sidx[keep], "ts": ts[keep], "svc": svc[keep], "vi": vi[keep],
              "err": err[keep], "dur": dur[keep], "local": S.span_local[sidx][keep]}
        order = np.lexsort((sk["local"], sk["rinst"], sk["ts"]))
        return {k: v[order] for k, v in sk.items()}

    @staticmethod
    def _stretch(dur, lat, inst_beg, parent_local):
        """Stretch affected spans by their factor and every ancestor by the largest delta below it."""
        delta = np.where(lat != 1.0, (dur * (lat - 1.0)).astype(np.int64), 0)
        has_p = parent_local >= 0
        child = np.nonzero(has_p)[0]
        prow = (inst_beg + parent_local)[has_p]
        up = delta.copy()
        for _ in range(64):
            new = up.copy()
            np.maximum.at(new, prow, up[child])
            if np.array_equal(new, up):
                break
            up = new
        return dur + up

    def logs_skeleton(self, a, b):
        S = self.seed_obj
        parts = []
        lo_a, hi_b = a - self.log_off_hi - self.margin_ns, b - self.log_off_lo + self.margin_ns
        for stream in (1, 2):
            n = self.n_inst if stream == 1 else self.n_inst2
            if n == 0 or len(S.logs_linked) == 0:
                continue
            lo, hi = self._inst_range(n, lo_a, hi_b)
            local = np.arange(lo, hi, dtype=np.int64)
            if stream == 1:
                t_inst = self._times(local, n, self.k["jit"])
                units = self._units(local)
                inst = local
            else:
                t_inst = self._times(local, n, self.k["jit2"])
                units = self._units(local, self.k["unit2"])
                inst = local + self.STREAM2
            rep, beg, within, sidx = self._expand(inst, t_inst, units, S.log_count, S.log_start)
            rinst, rt = inst[rep], t_inst[rep]
            svc = S.ll_svc[sidx]
            vi, err, _ = self.incident_masks(svc, rinst, rt)
            parts.append({"stream": np.full(len(sidx), stream, np.int64), "rinst": rinst, "sidx": sidx,
                          "ts": rt + S.ll_off[sidx], "svc": svc, "vi": vi, "err": err, "msg": sidx.copy()})
        if self.n_logs_sa and len(S.logs_sa):
            lo, hi = self._inst_range(self.n_logs_sa, a - self.margin_ns, b + self.margin_ns)
            j = np.arange(lo, hi, dtype=np.int64)
            sidx = (khash(self.k["sa"], j) % np.uint64(len(S.logs_sa))).astype(np.int64)
            ts = self._times(j, self.n_logs_sa, self.k["sajit"])
            svc = S.sa_svc[sidx]
            inst = j + self.STREAM3
            vi, _, _ = self.incident_masks(svc, inst, ts)
            parts.append({"stream": np.full(len(j), 3, np.int64), "rinst": inst, "sidx": sidx, "ts": ts, "svc": svc,
                          "vi": vi, "err": np.full(len(j), -1, np.int64), "msg": sidx + self.n_ll})
        if not parts:
            return {k: np.zeros(0, np.int64) for k in ("stream", "rinst", "sidx", "ts", "svc", "vi", "err", "msg",
                                                       "slot", "k", "kind")}
        sk = {k: np.concatenate([p[k] for p in parts]) for k in parts[0]}
        sk["slot"] = self.slot_of(sk["svc"], sk["rinst"])
        # copies: INC4 silences one pod then multiplies its rate; INC5 adds debug records to one service
        m = np.ones(len(sk["ts"]), np.int64)
        step = np.zeros(len(sk["ts"]), np.int64)
        kind = np.zeros(len(sk["ts"]), np.int64)
        c4, c5 = self.inc.get("INC4"), self.inc.get("INC5")
        if c4 and self.crash_slot >= 0:
            on = sk["slot"] == self.crash_slot
            sil = on & (sk["ts"] >= self.end_ns + c4["silent_from_s"] * NS) & (sk["ts"] < self.end_ns + c4["from_s"] * NS)
            burst = on & (sk["ts"] >= self.end_ns + c4["from_s"] * NS) & (sk["ts"] < self.end_ns + c4["to_s"] * NS)
            m[sil] = 0
            m[burst] = c4["log_rate_factor"]
            step[burst] = c4["copy_step_ms"] * MS
            kind[burst] = 1
        if c5 and c5["service"] in S.svc_index:
            dm = (sk["svc"] == S.svc_index[c5["service"]]) & (sk["ts"] >= self.end_ns + c5["from_s"] * NS) & \
                 (sk["ts"] < self.end_ns + c5["to_s"] * NS)
            m[dm] = 1 + c5["extra_logs_per_log"]
            step[dm] = c5["copy_step_ms"] * MS
            kind[dm] = 2
        rep = np.repeat(np.arange(len(m)), m)
        kk = np.arange(len(rep)) - (np.cumsum(m) - m)[rep]
        sk = {k: v[rep] for k, v in sk.items()}
        sk["k"] = kk
        sk["kind"] = np.where(kk > 0, kind[rep], 0)
        sk["ts"] = (sk["ts"] + kk * step[rep]) // MS * MS
        keep = (sk["ts"] >= a) & (sk["ts"] < b)
        sk = {k: v[keep] for k, v in sk.items()}
        order = np.lexsort((sk["k"], sk["sidx"], sk["rinst"], sk["stream"], sk["ts"]))
        sk = {k: v[order] for k, v in sk.items()}
        sk["slot"] = self.slot_of(sk["svc"], sk["rinst"])
        return sk

    def skeleton(self, signal, s):
        a, b = int(self.bounds[signal][s]), int(self.bounds[signal][s + 1])
        return self.spans_skeleton(a, b) if signal == "spans" else self.logs_skeleton(a, b)

    # -- materialisation ---------------------------------------------------------------------------------------------
    def spans_table(self, sk):
        S = self.seed_obj
        n = len(sk["ts"])
        rinst, sidx, ts = sk["rinst"], sk["sidx"], sk["ts"]
        take = pa.array(sidx)
        thi, tlo = khash(self.k["trace_hi"], rinst), khash(self.k["trace_lo"], rinst)
        sess, user, _ = self.ids(rinst)
        var = pa.array(self.variant(self.slot_of(sk["svc"], rinst), ts, sk["vi"]))
        parent = S.span_parent[sidx]
        sid = hex64(khash(self.k["span"], rinst, sk["local"]))
        pid = pc.if_else(pa.array(parent >= 0), hex64(khash(self.k["span"], rinst, np.maximum(parent, 0))), "")
        status = _c(S.spans, "status_code").take(take)
        smsg = _c(S.spans, "status_message").take(take)
        err = sk["err"]
        if (err >= 0).any():
            msgs = [i.get("status_message", "") for i in self.incidents]
            em = pa.array(err >= 0)
            status = pc.if_else(em, "Error", status)
            smsg = pc.if_else(em, pa.array([msgs[e] if e >= 0 else "" for e in err.tolist()], pa.string()), smsg)
        attrs = self.remap(_c(S.spans, "span_attributes").take(take), rinst, S.remap_span_keys, S.remap_span_types)
        ev = self._events(_c(S.spans, "events").take(take), ts)
        cols = {
            "row_id": None, "timestamp": pa.array(ts, pa.timestamp("ns", tz="UTC")), "trace_id": hex128(thi, tlo),
            "span_id": sid, "parent_span_id": pid, "trace_state": _c(S.spans, "trace_state").take(take),
            "span_name": _c(S.spans, "span_name").take(take), "span_kind": _c(S.spans, "span_kind").take(take),
            "service_name": self.svc_names.take(pa.array(sk["svc"])),
            "service_version": self.var_ver.take(var), "host_name": self.var_host.take(var),
            "k8s_pod_name": self.var_pod.take(var), "session_id": sess, "user_id": user,
            "duration_ns": pa.array(sk["dur"], pa.int64()), "status_code": status, "status_message": smsg,
            "http_route": S.span_http_route.take(take), "http_status_code": S.span_http_status.take(take),
            "scope_name": _c(S.spans, "scope_name").take(take), "scope_version": _c(S.spans, "scope_version").take(take),
            "resource_attributes": self.var_res.take(var), "span_attributes": attrs, "events": ev}
        return cols, n

    def _events(self, ev, span_ts):
        offs = ev.offsets.to_numpy()
        flat = ev.flatten()
        if len(flat) == 0:
            return pa.ListArray.from_arrays(pa.array(offs - offs[0], pa.int32()),
                                            pa.array([], type=EVENT_OUT), type=pa.list_(EVENT_OUT))
        row = np.repeat(np.arange(len(ev)), np.diff(offs))
        t = span_ts[row] + flat.field("offset_ns").to_numpy()
        st = pa.StructArray.from_arrays([pa.array(t, pa.timestamp("ns", tz="UTC")), flat.field("name"),
                                         flat.field("attributes")], fields=list(EVENT_OUT))
        return pa.ListArray.from_arrays(pa.array(offs - offs[0], pa.int32()), st, type=pa.list_(EVENT_OUT))

    def plant_ids(self, rinst, sidx, kk):
        """-> list of token-id arrays (one per draw group, -1 = nothing planted) and the joined suffix strings."""
        ids = []
        for gi, (_name, rate, opts) in enumerate(self.planted.groups):
            u = unit_float(khash(self.k[f"plant{gi}"], rinst, sidx, kk))
            t = np.floor(u / rate).astype(np.int64)
            hit = t < len(opts)
            tid = np.full(len(u), -1, np.int64)
            if hit.any():
                lit = np.array([o if not isinstance(o, tuple) else -2 for o in opts], np.int64)
                ti = t[hit]
                v = lit[ti]
                fam = v == -2
                if fam.any():
                    digit = (khash(self.k["rxd"], rinst[hit][fam], sidx[hit][fam], kk[hit][fam]) %
                             np.uint64(10)).astype(np.int64)
                    fam_base = np.array([o[1][0] if isinstance(o, tuple) else -1 for o in opts], np.int64)
                    v[fam] = fam_base[ti[fam]] + digit
                tid[hit] = v
            ids.append(tid)
        sfx = [self.plant_str.take(pa.array(t + 1)) for t in ids]
        suffix = pc.binary_join_element_wise(*sfx, "") if len(sfx) > 1 else sfx[0]
        return ids, suffix

    def logs_table(self, sk):
        S = self.seed_obj
        n = len(sk["ts"])
        stream, rinst, sidx, ts, kk, kind = sk["stream"], sk["rinst"], sk["sidx"], sk["ts"], sk["k"], sk["kind"]
        svc = sk["svc"]
        linked = stream < 3
        # seed columns: linked table rows, then standalone rows (index shifted by n_ll)
        both = self._seed_log_cols()
        gsidx = np.where(linked, sidx, sidx + self.n_ll)
        take = pa.array(gsidx)
        sev_t = pc.fill_null(both["severity_text"].take(take), "")
        sev_n = pc.fill_null(both["severity_number"].take(take), 0).to_numpy(zero_copy_only=False).astype(np.int64)
        msg = sk["msg"].copy()
        err = sk["err"]
        for e in np.unique(err[err >= 0]):
            key = self.incidents[int(e)]["id"].split("-")[0]
            msk = err == e
            msg[msk] = self.inc_msg[key]
            sev_n[msk] = SEV_ERROR
        crash, dbg = kind == 1, kind == 2
        if crash.any():
            msg[crash] = self.inc_msg["INC4"]
            sev_n[crash] = SEV_ERROR
        if dbg.any():
            msg[dbg] = self.inc_msg["INC5"]
            sev_n[dbg] = SEV_DEBUG
        sev_override = (err >= 0) | crash | dbg
        if sev_override.any():
            sev_t = pc.if_else(pa.array(sev_override), self.level_by_sev.take(pa.array(sev_n)), sev_t)
        level = self.level_by_sev.take(pa.array(sev_n))
        # trace context
        thi, tlo = khash(self.k["trace_hi"], rinst), khash(self.k["trace_lo"], rinst)
        tid = pc.if_else(pa.array(linked), hex128(thi, tlo), "")
        span_local = np.where(linked, _c(S.logs_linked, "span_local").to_numpy()[np.where(linked, sidx, 0)], -1)
        spid = pc.if_else(pa.array(span_local >= 0), hex64(khash(self.k["span"], rinst, np.maximum(span_local, 0))), "")
        sess, user, uid = self.ids(rinst)
        sess = pc.if_else(pa.array(linked), sess, "")
        user = pc.if_else(pa.array(linked), user, "")
        var = pa.array(self.variant(sk["slot"], ts, sk["vi"]))
        # format per row
        fmt = self.svc_fmt[svc].copy()
        acc = fmt == F.ACCESS
        share = self.svc_access_share[svc]
        partial = acc & (share < 1.0)
        if partial.any():
            u = unit_float(khash(self.k["fmt"], rinst[partial], sidx[partial], kk[partial]))
            sub = np.where(u < share[partial], F.ACCESS, F.PLAIN)
            fmt[partial] = sub
        fmt[(kind > 0) & (fmt == F.ACCESS)] = F.PLAIN   # incident copies are application records
        planted, suffix = self.plant_ids(rinst, sidx, kk)
        body, status = self._bodies(fmt, msg, level, suffix, ts, tid, svc, rinst, sidx, kk, uid, linked, err, sess)
        is_acc = pa.array(fmt == F.ACCESS)
        cols = {
            "row_id": None, "timestamp": pa.array(ts, pa.timestamp("ns", tz="UTC")),
            "observed_timestamp": pa.array((ts + self._obs_delta(stream, sidx)) // MS * MS,
                                           pa.timestamp("ns", tz="UTC")),
            "trace_id": tid, "span_id": spid, "trace_flags": both["trace_flags"].take(take),
            "severity_text": sev_t, "severity_number": pa.array(sev_n.astype(np.uint8), pa.uint8()),
            "service_name": self.svc_names.take(pa.array(svc)),
            "service_version": self.var_ver.take(var), "host_name": self.var_host.take(var),
            "k8s_namespace_name": self.svc_ns.take(pa.array(svc)),
            "k8s_pod_name": self.var_pod.take(var), "session_id": sess, "user_id": user,
            "cluster_region": self.var_region.take(var),
            "logtype": pc.if_else(is_acc, "access", self.svc_logtype.take(pa.array(svc))),
            "http_status": pc.if_else(is_acc, pc.cast(pa.array(status), pa.string()), ""),
            "body": body, "scope_name": both["scope_name"].take(take), "scope_version": both["scope_version"].take(take),
            "resource_attributes": self.var_res.take(var),
            "log_attributes": self.remap(both["log_attributes"].take(take), rinst, S.remap_log_keys,
                                         S.remap_log_types)}
        return cols, n, planted, fmt

    def _seed_log_cols(self):
        if getattr(self, "_slc", None) is None:
            S = self.seed_obj
            self._slc = {col: _cat([_c(S.logs_linked, col), _c(S.logs_sa, col)], _c(S.logs_linked, col).type)
                         for col in ("severity_text", "severity_number", "trace_flags", "scope_name", "scope_version",
                                     "log_attributes")}
        return self._slc

    def _obs_delta(self, stream, sidx):
        S = self.seed_obj
        dl = S.logs_linked["observed_delta_ns"].to_numpy()
        ds = S.logs_sa["observed_delta_ns"].to_numpy()
        out = np.zeros(len(sidx), np.int64)
        lk = stream < 3
        if lk.any():
            out[lk] = dl[sidx[lk]]
        if (~lk).any():
            out[~lk] = ds[sidx[~lk]]
        return out

    def _bodies(self, fmt, msg, level, suffix, ts, tid, svc, rinst, sidx, kk, uid, linked, err, sess):
        n = len(fmt)
        order = np.argsort(fmt, kind="stable")
        inv = np.empty(n, np.int64)
        inv[order] = np.arange(n)
        pieces = []
        status_all = np.zeros(n, np.int64)
        lvl = level
        for f in (F.PLAIN, F.ACCESS, F.JSON_LEVEL, F.JSON_LOGLEVEL):
            idx = order[fmt[order] == f]
            if len(idx) == 0:
                continue
            ia = pa.array(idx)
            sfx = suffix.take(ia)
            m = pa.array(msg[idx])
            if f == F.PLAIN:
                raw = self.msg_raw.take(m)
                dbg = msg[idx] == self.inc_msg.get("INC5", -1)
                if dbg.any():  # debug records carry a varying cache key
                    key = hex64(khash(self.k["dbg"], rinst[idx], sidx[idx], kk[idx]))
                    raw = pc.if_else(pa.array(dbg), pc.binary_join_element_wise(raw, " key=", key, ""), raw)
                pieces.append(pc.binary_join_element_wise(raw, sfx, ""))
            elif f == F.JSON_LEVEL:
                tsa = pa.array(ts[idx] // MS, pa.timestamp("ms", tz="UTC"))
                iso = pc.strftime(tsa, format="%Y-%m-%dT%H:%M:%S")
                pieces.append(pc.binary_join_element_wise(
                    '{"level":"', lvl.take(ia), '","ts":"', iso, 'Z","msg":"', self.msg_esc.take(m), sfx,
                    '","trace_id":"', tid.take(ia), '"}', ""))
            elif f == F.JSON_LOGLEVEL:
                pieces.append(pc.binary_join_element_wise(
                    '{"LOG_LEVEL":"', lvl.take(ia), '","message":"', self.msg_esc.take(m), sfx, '","logger":"',
                    self.svc_logger_arr.take(pa.array(svc[idx])), '"}', ""))
            else:
                g = np.where(linked[idx], sidx[idx], sidx[idx] + self.n_ll)
                st = self.req_status[g].copy()
                u = unit_float(khash(self.k["status"], rinst[idx], sidx[idx], kk[idx]))
                draw = u < self.tier.status_mix_share
                if draw.any():
                    u2 = unit_float(khash(self.k["status2"], rinst[idx][draw], sidx[idx][draw], kk[idx][draw]))
                    st[draw] = self.mix_codes[np.searchsorted(self.mix_cdf, u2, side="right").clip(0, len(self.mix_codes) - 1)]
                st[err[idx] >= 0] = 503
                status_all[idx] = st
                byt = self.req_bytes[g].copy()
                nb = byt < 0
                if nb.any():
                    hb = unit_float(khash(self.k["bytes"], rinst[idx][nb], sidx[idx][nb]))
                    byt[nb] = (200 * np.exp(hb * 6.0)).astype(np.int64)
                uidx = uid[idx]
                noid = ~linked[idx]
                key = np.where(noid, rinst[idx], uidx)
                ua = self.ua_pool.take(pa.array((khash(self.k["ua"], key) % np.uint64(len(self.ua_pool))).astype(np.int64)))
                h = khash(self.k["ip"], key)
                octs = [((h >> np.uint64(s)) & np.uint64(255)).astype(np.int64) for s in (0, 8, 16, 24)]
                octs[0] = 11 + octs[0] % 212
                ip = pc.binary_join_element_wise(*[pc.cast(pa.array(o), pa.string()) for o in octs], ".")
                path = self.req_path.take(pa.array(g))
                has_q = pc.match_substring(path, "?")
                sep = pc.if_else(has_q, "&", "?")
                sessv = pc.if_else(pa.array(linked[idx]), sess.take(ia), hex64(khash(self.k["sess"], rinst[idx])))
                uri = pc.binary_join_element_wise(path, sep, "session_id=", sessv, "")
                rid = hex64(khash(self.k["req"], rinst[idx], sidx[idx], kk[idx]))
                pieces.append(pc.binary_join_element_wise(
                    "logtype=ws:access http_status=", pc.cast(pa.array(st), pa.string()),
                    " method=", self.req_method.take(pa.array(g)), ' uri="', uri, '" bytes=',
                    pc.cast(pa.array(byt), pa.string()), " duration_ms=", pc.cast(pa.array(self.req_dur[g]), pa.string()),
                    ' user_agent="', ua, '" true_client_ip=', ip, " request_id=", rid, sfx, ""))
        body = _cat(pieces).take(pa.array(inv))
        return body, status_all


def _b36(b, n):
    x = int.from_bytes(b, "big")
    a = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = []
    for _ in range(n):
        x, r = divmod(x, 36)
        out.append(a[r])
    return "".join(out)


# ---- workers --------------------------------------------------------------------------------------------------------
_PLAN = None


def _init(seed_dir, tier, seed):
    global _PLAN
    _PLAN = Plan(seed_dir, tier, seed)


def _count(job):
    signal, s0, s1 = job
    return signal, s0, [len(_PLAN.skeleton(signal, s)["ts"]) for s in range(s0, s1)]


def _work(job):
    signal, f, out_dir, offsets = job
    plan = _PLAN
    R = plan.tier.rows_per_file
    total = int(offsets[-1])
    a, b = f * R, min((f + 1) * R, total)
    s0 = int(np.searchsorted(offsets, a, side="right") - 1)
    s1 = int(np.searchsorted(offsets, b, side="left"))
    schema = SPANS_SCHEMA if signal == "spans" else LOGS_SCHEMA
    rel = f"{signal}/part-{f:06d}.parquet"
    path = os.path.join(out_dir, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    w = pq.ParquetWriter(tmp, schema, **WRITER_OPTS)
    buf, nbuf = [], 0
    s1sum = s2sum = s3sum = 0
    planted = np.zeros(len(plan.planted.strings), np.int64)
    fmt_counts = np.zeros(4, np.int64)
    t_first = t_last = None
    for s in range(s0, max(s1, s0 + 1)):
        lo, hi = max(a, offsets[s]) - offsets[s], min(b, offsets[s + 1]) - offsets[s]
        if hi <= lo:
            continue
        sk = plan.skeleton(signal, s)
        assert len(sk["ts"]) == offsets[s + 1] - offsets[s], "slice count changed between passes"
        sk = {k: v[lo:hi] for k, v in sk.items()}
        if signal == "spans":
            cols, n = plan.spans_table(sk)
        else:
            cols, n, pl, fmt = plan.logs_table(sk)
            for t in pl:
                t = t[t >= 0]
                if len(t):
                    planted += np.bincount(t, minlength=len(planted))
            fmt_counts += np.bincount(fmt, minlength=4)
        rid = np.arange(offsets[s] + lo, offsets[s] + hi, dtype=np.uint64)
        cols["row_id"] = pa.array(rid)
        arrays = [cols[fl.name] if cols[fl.name].type == fl.type else cols[fl.name].cast(fl.type) for fl in schema]
        t = pa.Table.from_arrays(arrays, schema=schema)
        ri = rid.astype(np.int64)
        s1sum += int((ri % P).sum())
        s2sum += int(((ri * 7919) % P).sum())
        if signal == "spans":
            s3sum += int((sk["dur"] % P).sum())
        else:
            s3sum += int(pc.sum(pc.utf8_length(t["body"])).as_py() or 0)
        t_first = int(sk["ts"][0]) if t_first is None else t_first
        t_last = int(sk["ts"][-1])
        buf.append(t)
        nbuf += t.num_rows
        if nbuf >= ROW_GROUP:
            cat = pa.concat_tables(buf)
            k = (nbuf // ROW_GROUP) * ROW_GROUP
            w.write_table(cat.slice(0, k), row_group_size=ROW_GROUP)
            rest = cat.slice(k)
            buf, nbuf = ([rest] if rest.num_rows else []), rest.num_rows
    if nbuf:
        w.write_table(pa.concat_tables(buf), row_group_size=ROW_GROUP)
    w.close()
    os.replace(tmp, path)
    out = {"path": rel, "signal": signal, "rows": b - a, "row_id_first": a, "row_id_last": b - 1,
           "bytes": os.path.getsize(path), "sha256": _sha_file(path), "ts_first_ns": t_first, "ts_last_ns": t_last,
           "_sums": [s1sum, s2sum, s3sum]}
    if signal == "logs":
        out["_planted"] = planted.tolist()
        out["_formats"] = fmt_counts.tolist()
    return out


def generate(seed_dir, out_dir, tier_name="S", seed=42, workers=1, overrides=None):
    tier = Tier(**{**asdict(TIERS[tier_name]), **(overrides or {})})
    t0 = time.time()
    plan = Plan(seed_dir, tier, seed)
    count_jobs = []
    for sig in ("logs", "spans"):
        K = len(plan.bounds[sig]) - 1
        step = max(1, K // max(1, workers * 4))
        count_jobs += [(sig, s, min(K, s + step)) for s in range(0, K, step)]
    if workers <= 1:
        global _PLAN
        _PLAN = plan
        mapper, pool = map, None
    else:
        pool = get_context("spawn").Pool(workers, initializer=_init, initargs=(seed_dir, tier, seed))
        mapper = lambda fn, it: pool.imap(fn, it, chunksize=1)  # noqa: E731
    try:
        counts = {sig: np.zeros(len(plan.bounds[sig]) - 1, np.int64) for sig in ("logs", "spans")}
        for sig, s0, cs in mapper(_count, count_jobs):
            counts[sig][s0:s0 + len(cs)] = cs
        t_count = time.time() - t0
        offsets = {sig: np.concatenate([[0], np.cumsum(c)]).astype(np.int64) for sig, c in counts.items()}
        R = tier.rows_per_file
        jobs = [(sig, f, out_dir, offsets[sig]) for sig in ("logs", "spans")
                for f in range((int(offsets[sig][-1]) + R - 1) // R)]
        jobs.sort(key=lambda j: -(1 if j[0] == "logs" else 0))  # logs are slower; start them first
        results = list(mapper(_work, jobs))
    finally:
        if pool is not None:
            pool.close()
            pool.join()
    wall = time.time() - t0
    files = sorted(results, key=lambda r: r["path"])
    sums = {sig: [0, 0, 0] for sig in ("logs", "spans")}
    planted = np.zeros(len(plan.planted.strings), np.int64)
    fmts = np.zeros(4, np.int64)
    for r in files:
        for i, v in enumerate(r.pop("_sums")):
            sums[r["signal"]][i] += v
        if "_planted" in r:
            planted += np.array(r.pop("_planted"), np.int64)
            fmts += np.array(r.pop("_formats"), np.int64)
    n_logs, n_spans = int(offsets["logs"][-1]), int(offsets["spans"][-1])
    checks = {"logs": {"count": n_logs, "sum_rid_mod_p": sums["logs"][0], "sum_rid7919_mod_p": sums["logs"][1],
                       "sum_body_chars": sums["logs"][2]},
              "spans": {"count": n_spans, "sum_rid_mod_p": sums["spans"][0], "sum_rid7919_mod_p": sums["spans"][1],
                        "sum_duration_mod_p": sums["spans"][2]}}
    manifest = {
        "generator": "obgen", "version": __version__, "pyarrow": pa.__version__, "numpy": np.__version__,
        "tier": asdict(tier), "seed": seed,
        "window": {"start_ns": plan.start_ns, "end_ns": plan.end_ns, "end": tier.end},
        "row_order": "ascending timestamp within each file and across the files of a signal; ties by stream, "
                     "instance, seed row, copy",
        "timestamps": {"logs": "whole milliseconds (timestamp and observed_timestamp)", "spans": "nanoseconds"},
        "rows": {"logs": n_logs, "spans": n_spans, "trace_instances": plan.n_inst,
                 "unsampled_trace_instances": plan.n_inst2, "logs_standalone_target": plan.n_logs_sa},
        "slices": {sig: len(plan.bounds[sig]) - 1 for sig in plan.bounds},
        "pods": {"replicas_per_service": tier.replicas, "pod_names_total": plan.n_pods_total * plan.nv,
                 "lifetime": {"median_h": tier.pod_life_median_h, "lognormal_sigma": tier.pod_life_sigma},
                 "replica_choice": "skewed: replica floor(R*u^2), replica 0 takes 1/sqrt(R) of a service's records"},
        "formats": {"rows": {F.FORMAT_NAMES[i]: int(fmts[i]) for i in range(4)},
                    "share": {F.FORMAT_NAMES[i]: round(float(fmts[i]) / max(1, n_logs), 4) for i in range(4)},
                    "access_services": {s: (1.0 if s == "frontend-proxy" else tier.frontend_access_share)
                                        for s in F.ACCESS_SERVICES},
                    "json_level_services": list(F.JSON_LEVEL_SERVICES),
                    "json_loglevel_services": dict(F.JSON_LOGLEVEL_SERVICES)},
        "suite_q": {"regions": F.REGIONS, "namespaces": F.NAMESPACE_OF, "default_namespace": F.DEFAULT_NAMESPACE,
                    "logtypes": F.LOGTYPE_OF, "default_logtype": F.DEFAULT_LOGTYPE, "status_mix": F.STATUS_MIX},
        "planted": {**plan.planted.describe(), "rows_planted": planted.tolist()},
        "incidents": plan.incidents, "seed_sha256": plan.seed_obj.sha256,
        "checksums": checks, "files": files,
    }
    if plan.seed_obj.types is not None:   # D-164: the type of every attribute key (seed_types.json)
        manifest["attribute_types"] = plan.seed_obj.types
    with open(os.path.join(out_dir, "manifest.json"), "w") as f:
        json.dump(manifest, f, indent=1, sort_keys=True)
    with open(os.path.join(out_dir, "gen-report.json"), "w") as f:  # run facts that are not part of the dataset
        json.dump({"count_pass_s": round(t_count, 2), "wall_s": round(wall, 2), "workers": workers}, f, indent=1)
    return manifest, wall
