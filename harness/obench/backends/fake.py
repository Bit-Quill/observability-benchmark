# SPDX-License-Identifier: Apache-2.0
"""In-process fake of every contract type, for tests, dry runs and `obench run --env fake`.

The fake never talks to anything. Latencies follow the synthetic model of the mock report (a per-query base drawn
from its selectivity class, a per-system factor, log-normal noise, slower warm-up/first-run/cold executions and a
load factor that grows with in-flight requests, so rate sweeps show a knee). Answers are generated per query from its
equivalence rule so that both systems agree: exact values are equal, approximate metrics (percentiles, distinct
counts) are within the plan tolerance of the exact reference, and row fetches return valid rows of a shared universe.
Faults can be injected through env["fake"] (see FAULT KEYS below). Every number the fake produces is synthetic.

query_id convention (set by the core, parsed here): "<unit>:<qid>:<purpose>:<literal_key>:<n>".

FAULT KEYS in env["fake"]: fail: {"<qid>@<system>": "error"|"timeout"|"rejected"}, serial_fail (D-184: only the
serial executions, purposes warmup, hot and first_run; with "+probe" the TC-SER-06 executions too): {"<qid>@<system>":
"timeout"|"rejected"|"error5xx"|"error"[/N][+probe]}, /N failing every N-th execution by its iteration,
mismatch: ["<qid>@<system>"],
explain_fail: ["<qid>@<system>"], qualify_fail: ["TC-ENV-01", "G-16", ...], latency_scale: {"os": 1.0, "ch": 1.0},
text_index_unused: true (the G-19 index analysis shows no use of idx_lower_body or of a W2 text index).
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import threading

from .. import clock as clockmod
from .base import Result

BASE = {"point": (15, 60), "very": (15, 60), "low": (40, 250), "low-medium": (60, 300), "medium": (120, 700),
        "high": (300, 3000), "full": (600, 5000), "root": (200, 1500), "term": (60, 400), "ERROR+": (150, 800),
        "server": (300, 2500), "all": (600, 5000), "0.01%-0.1%": (60, 400), "0.01%-1%": (60, 400),
        "0.1%-5%": (300, 2500)}
_LOCK = threading.Lock()
_CATALOG = {}


def _rng(*parts) -> random.Random:
    return random.Random(int(hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:16], 16))


def _catalog(env):
    c = env.get("_catalog")
    if c is not None:
        return c
    with _LOCK:
        if "default" not in _CATALOG:
            from .. import catalog
            _CATALOG["default"] = catalog.load(env.get("catalog_dir"))
        return _CATALOG["default"]


def _state(env):
    st = env.get("_fake_state")
    if st is None:
        st = env["_fake_state"] = {}
    st.setdefault("markers", {})
    return st


def parse_query_id(qid_str: str) -> dict:
    parts = (qid_str or "").split(":")
    if len(parts) < 5:
        return {"unit": "", "qid": parts[0] if parts else "", "purpose": "hot", "lk": "", "n": 0}
    return {"unit": parts[0], "qid": parts[1], "purpose": parts[2], "lk": parts[3], "n": parts[4]}


# ----------------------------------------------------------------------------------------------------------------
# pools
def make_pools(params: dict) -> dict:
    """A synthetic pools document matching params.yaml (sizes + 2 so first-run and cold elements are reserved)."""
    gens = {
        "services_top": lambda i: "svc-%02d" % i, "fulltext_terms": lambda i: "obterm%02d" % i,
        "phrases": lambda i: "obword%02d obtail%02d" % (i, i), "trace_ids": lambda i: hashlib.md5(b"t%d" % i).hexdigest(),
        "pods": lambda i: "svc-%02d-pod-%02d" % (i % 12, i), "routes": lambda i: "/api/r%02d" % i,
        "versions": lambda i: "1.%d.0" % i, "like_fragments": lambda i: "frag%02d" % i,
        "regexes": lambda i: "obterm0[%d-9]" % (i % 9)}
    doc = {}
    end = params.get("dataset_end", "2026-01-08T00:00:00Z").replace("T", " ").rstrip("Z")
    for name, sp in (params.get("pools") or {}).items():
        if "source" not in sp:
            continue
        key = sp["source"].split("#", 1)[1]
        if sp.get("by") == "offset":         # D-98 windowed pools: one list per window offset label
            n = int(sp.get("size", 6))
            doc[key] = {"%dd" % d: [{"value": hashlib.md5(b"t%d-%d" % (d, i)).hexdigest(), "rows": 10 + i}
                                    for i in range(n)] for d in range(7)}
            continue
        if sp.get("by") in ("within", "overlap"):   # valid over the whole dataset
            doc[key] = [{"value": "%s-%02d" % (name, i), "from": "2025-12-31 00:00:00", "to": end} for i in range(6)]
            continue
        n = int(sp.get("size", 6)) + 2
        g = gens.get(key, lambda i, k=key: "%s-%02d" % (k, i))
        doc[key] = [{"value": g(i), "rows": 1000 + 37 * i} for i in range(n)]
    return doc


# ----------------------------------------------------------------------------------------------------------------
# answers
def _keys(eq):
    ks = list(eq.get("keys") or [])
    if eq.get("key") and eq.get("rule") not in ("topn_ties", "sorted_prefix"):
        ks.append(eq["key"])
    return ks


def _shape(q):
    """(rule, key columns, metric columns {name: rule}, count column)"""
    eq = q.equivalence or {}
    rule = eq.get("rule", "exact")
    metrics = dict(eq.get("metrics") or {})
    count = eq.get("count")
    if rule == "distinct":
        keys = [eq["key"]] if eq.get("key") else []
        metrics = metrics or {"dc": "distinct"}
    elif rule == "topn_by_approx_metric":
        keys = ["item"]
        metrics = {eq.get("metric", "p99"): "percentile", (count or "n"): "exact"}
        count = count or "n"
    elif rule in ("topn_ties",):
        keys = [c for c in eq.get("compare") or [] if c != eq.get("key")] or ["item"]
        metrics = {eq.get("key", "cnt"): "exact"}
    else:
        keys = _keys(eq)
    if count and count not in metrics:
        metrics[count] = "exact"
    return rule, keys, metrics, count


BASE_COLS = ["row_id", "@timestamp", "body", "resource.attributes.k8s.pod.name"]


def _fetch_cols(q):
    """Columns of a row-fetch answer: the base columns, the rule's sort key and its `columns` (D-104)."""
    eq = q.equivalence or {}
    out = list(BASE_COLS)
    for c in [eq.get("key")] + list(eq.get("columns") or []):
        if c and c not in out:
            out.append(c)
    return out


WINDOW_TS = re.compile(r"'(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d)Z?'")


def _window_ms(q, text):
    """(start ms, span ms) of a rule with `window_column` (D-180), from the first two timestamps of the rendered
    text, so the fake's rows lie in the execution's window; None otherwise."""
    if not (q.equivalence or {}).get("window_column") or not text:
        return None
    import calendar
    import time as _t
    ts = [calendar.timegm(_t.strptime(x.replace("T", " "), "%Y-%m-%d %H:%M:%S")) * 1000
          for x in WINDOW_TS.findall(text)[:2]]
    return (ts[0], max(1, min(900000, ts[1] - ts[0]))) if len(ts) == 2 and ts[1] > ts[0] else None


def _universe(q, lk, n_hint=100, text=None):
    """Shared row universe for row-fetch rules: rows (row_id, ts, body, sortkey) that satisfy the query's predicate."""
    r = _rng(q.id, lk, "universe")
    m = r.randint(n_hint, n_hint * 2)
    base = 1767225600000
    win = _window_ms(q, text)
    span = 900000
    if win:
        base, span = win
    extra = [c for c in _fetch_cols(q) if c not in BASE_COLS]
    rows = []
    for k in range(m):
        rid = r.randint(0, 10**9)
        ts = base + r.randint(0, span - 1) if win else base + r.randint(0, 900000)
        row = {"row_id": rid, "@timestamp": ts, "body": "body %08d %s" % (rid, q.id),
               "resource.attributes.k8s.pod.name": "pod-%03d" % (k % max(3, m // 3))}
        for c in extra:   # timestamps and numbers as ints (sorted descending), other fields as text
            if c in ("timestamp", "ts"):
                row[c] = ts
            elif c.endswith("_ns") or c.endswith("number"):
                row[c] = r.randint(0, 10**6)
            else:
                row[c] = "%s-%d" % (c, k % 7)
        rows.append(row)
    return rows


def _n_of(q, size_limit):
    n = (q.equivalence or {}).get("n", 100)
    return int(size_limit) if isinstance(n, str) else int(n)


def answer(q, system, purpose, lk, os_size_limit=10000, text=None):
    """(columns, rows) for one execution of q (text: the rendered query, for a sample row's window)."""
    rule, keys, metrics, count = _shape(q)
    eq = q.equivalence or {}
    r = _rng(q.id, lk)
    noise = _rng(q.id, lk, system, purpose)
    exact_ref = purpose == "ref"
    if rule in ("any_n", "sorted_prefix"):
        n = _n_of(q, os_size_limit)
        uni = _universe(q, lk, min(n, 200), text)
        sk = eq.get("key") if rule == "sorted_prefix" else None
        if sk:
            uni = sorted(uni, key=lambda x: (-x[sk] if isinstance(x[sk], int) else x[sk], x["row_id"]))
            rows = uni[:n]
        else:
            rows = list(uni)
            if eq.get("distinct"):
                seen, dd = set(), []
                for x in rows:
                    if x[eq["distinct"]] not in seen:
                        seen.add(x[eq["distinct"]])
                        dd.append(x)
                rows = dd
            noise.shuffle(rows)
            rows = rows[:n]
        cols = _fetch_cols(q)
        return cols, [[x[c] for c in cols] for x in rows]
    if rule in ("exact", "float_abs") and not keys:
        ncol = 1 if rule == "exact" else 5
        cols = ["value"] if ncol == 1 else ["pct%d" % i for i in range(ncol)]
        vals = [r.randint(0, 10**6) if rule == "exact" else round(r.uniform(0, 100), 2) for _ in cols]
        return cols, [vals]
    n_groups = r.randint(3, 40)
    if rule == "topn_by_approx_metric" or rule == "topn_ties":
        n_groups = 10
    if not keys:    # an aggregate without group keys returns one row
        n_groups = 1
    cols = keys + list(metrics)
    if not cols:
        cols = ["k", "v"]
        keys, metrics = ["k"], {"v": "exact"}
    rows = []
    for g in range(n_groups):
        row = []
        for k in keys:
            row.append("%s-%03d" % (k.split(".")[-1], g))
        for mname, mrule in metrics.items():
            exact = r.uniform(1000, 10**6) if mrule in ("percentile", "float", "distinct") else r.randint(1000, 10**6)
            if mrule == "percentile" and not exact_ref:
                exact *= 1 + noise.uniform(-0.03, 0.03)
            elif mrule == "distinct":
                exact = round(exact) if exact_ref else round(exact * (1 + noise.uniform(-0.005, 0.005)))
            row.append(exact)
        rows.append(row)
    if rule in ("topn_ties",):
        rows.sort(key=lambda x: -x[-1])
        extra = [c for c in eq.get("columns") or [] if c not in cols]
        if extra:      # a top-N with one sample row per group (Q40): the row's fields, its time the window start
            m = re.search(r"'(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:\.\d+)?)Z?'", text or "")
            t0 = m.group(1) if m else "2026-01-07 23:00:00"
            cols = cols + extra
            rows = [x + [t0 if c == eq.get("sample_time") else "%s-%03d" % (c.split(".")[-1], g)
                         for c in extra] for g, x in enumerate(rows)]
    elif rule == "topn_by_approx_metric":
        rows.sort(key=lambda x: -x[1])
    return cols, rows


def _perturb(cols, rows):
    if rows:
        rows = [list(x) for x in rows]
        v = rows[0][-1]
        rows[0][-1] = (v + 1) if isinstance(v, (int, float)) else str(v) + "x"
    return cols, rows


def fake_body(system, status, err, cols, rows) -> bytes:
    """D-130: a response body in the engine's own format, PPL `schema` + `datarows` or ClickHouse JSONCompact with
    its `statistics`; an error body is the error text, a timeout has none."""
    if status == "timeout":
        return b""
    if status != "ok":
        return str(err or status).encode()
    if system == "os":
        j = {"schema": [{"name": c, "type": "string"} for c in cols], "datarows": rows, "total": len(rows),
             "size": len(rows), "status": 200}
    else:
        j = {"meta": [{"name": c, "type": "String"} for c in cols], "data": rows, "rows": len(rows),
             "statistics": {"elapsed": 0.001, "rows_read": len(rows), "bytes_read": 0}}
    return json.dumps(j, default=str).encode()


# ----------------------------------------------------------------------------------------------------------------
# backend
class FakeBackend:
    def __init__(self, env, system, lang):
        self.env, self.system, self.lang = env, system, lang
        self.clock = clockmod.make(env)
        self.cfg = env.get("fake") or {}
        self.inflight = 0
        self._n = 0

    # -- latency model
    def _base_ms(self, qid):
        q = _catalog(self.env).queries.get(qid)
        sel = str(getattr(q, "meta", {}).get("selectivity", "")) if q else ""
        key = sel.split()[0].strip('"(') if sel else ""
        lo, hi = BASE.get(key, (100, 800))
        r = _rng("base", qid)
        ch = math.exp(r.uniform(math.log(lo), math.log(hi)))
        os_ = ch * math.exp(r.gauss(0.0, 0.7))
        scale = float((self.cfg.get("latency_scale") or {}).get(self.system, 1.0))
        # cs (the ClickStack schema on the same ClickHouse nodes) reads maps where the exporter schema reads the same
        # maps or materialized columns: a little slower in the model, so the two comparisons differ
        return (os_ if self.system == "os" else ch * (1.15 if self.system == "cs" else 1.0)) * scale

    def _latency_ms(self, qid, purpose, i):
        r = _rng("lat", self.system, qid, purpose, i, self._n)
        ms = self._base_ms(qid) * math.exp(r.gauss(0, 0.06))
        if purpose == "warmup":
            ms *= 1 + 2.0 * math.exp(-float(i) / 2.0)
        elif purpose == "first_run":
            ms *= r.uniform(1.5, 4.0)
        elif purpose == "cold":
            ms *= r.uniform(3.0, 6.0) if i == 0 else r.uniform(1.2, 1.8)
        elif purpose in ("ref", "pred", "count"):
            ms *= 2.0
        knee = float((self.cfg.get("concurrency_knee") or {}).get(self.system, 24 if self.system == "os" else 40))
        ms *= 1 + 0.3 * (self.inflight / knee) ** 2
        return ms

    def set_inflight(self, k: int) -> None:   # optional hook used by simulated open-loop drivers
        self.inflight = k

    def running(self, prefix):
        """D-97 drain signal of the fake: nothing outlives its request."""
        return 0, "fake"

    def execute(self, text, *, timeout_s, query_id, capture=True, raw=False):
        self._n += 1
        p = parse_query_id(query_id)
        qid, purpose = p["qid"], p["purpose"]
        t0 = self.clock.now_ns()
        idx = str(p["n"]).split("-")[0]
        lat = self._latency_ms(qid, purpose, int(idx) if idx.isdigit() else 0)
        fail = (self.cfg.get("fail") or {}).get("%s@%s" % (qid, self.system))
        status, err, http = "ok", None, 200
        sf = (self.cfg.get("serial_fail") or {}).get("%s@%s" % (qid, self.system))
        if sf and fail is None:
            probe = sf.endswith("+probe")
            spec, _, every = sf.replace("+probe", "").partition("/")
            on = purpose in ("warmup", "hot", "first_run") or (probe and purpose.startswith("overlimit"))
            k = int(idx) if idx.isdigit() else 0
            if on and (not every or k % int(every) == 0):
                fail = spec
        if fail == "error5xx":
            status, err, http = "error", 'HTTP 500: {"error": {"reason": "injected engine error", "type": ' \
                '"RuntimeException"}, "status": 500}', 500
            lat = min(lat, 5.0)
        elif fail in ("error", "rejected"):
            status, err, http = fail, "injected %s" % fail, 400 if fail == "error" else 429
            lat = min(lat, 5.0)
        if lat > timeout_s * 1000 or fail == "timeout":
            status, err, http = "timeout", "client timeout after %.1f s" % timeout_s, None
            lat = timeout_s * 1000
        self.clock.sleep(lat / 1000.0)
        t1 = t0 + int(lat * 1e6)
        cols, rows = [], []
        if status == "ok":
            cols, rows = self._answer(qid, purpose, p["lk"], text)
        sqid = query_id if self.system == "ch" else None
        res = Result(status=status, t_start_ns=t0, t_end_ns=t1, columns=cols, rows=rows if capture else None,
                     n_rows=len(rows), n_bytes=len(json.dumps(rows, default=str)) if status == "ok" else 0,
                     http_status=http, error=err, server_query_id=sqid)
        if raw:
            res.raw = fake_body(self.system, status, err, cols, rows)
        return res

    def _answer(self, qid, purpose, lk, text):
        cat = _catalog(self.env)
        if qid == "FRS-MARKER":
            m = re.search(r"'([0-9a-f]{32})'", text)
            vis = _state(self.env)["markers"].get(self.system, {}).get(m.group(1) if m else "")
            return ["n"], [[1 if vis is not None and self.clock.wall_s() >= vis else 0]]
        q = cat.queries.get(qid)
        if q is None:
            return ["value"], [[1]]
        size_limit = int(self.env.get("os_size_limit", 10000))
        if purpose == "count":
            rule = (q.equivalence or {}).get("rule")
            if rule in ("any_n", "sorted_prefix"):
                uni = _universe(q, lk, min(_n_of(q, size_limit), 200), text)
                if q.equivalence.get("distinct"):
                    uni = list({x[q.equivalence["distinct"]]: x for x in uni}.values())
                return ["n"], [[len(uni)]]
            return ["n"], [[0]]
        if purpose == "pred":
            uni = _universe(q, lk, min(_n_of(q, size_limit), 200), text)
            cols = _fetch_cols(q)
            ids = set(int(x) for x in re.findall(r"\b\d{1,15}\b", text.rsplit(" IN ", 1)[-1]))
            return cols, [[x[c] for c in cols] for x in uni if x["row_id"] in ids or x["@timestamp"] in ids]
        cols, rows = answer(q, self.system, purpose, lk, size_limit, text=text)
        if "%s@%s" % (qid, self.system) in (self.cfg.get("mismatch") or []) and purpose != "ref":
            cols, rows = _perturb(cols, rows)
        return cols, rows

    def noop(self):
        t0 = self.clock.now_ns()
        ms = _rng("noop", self.system, self._n).uniform(0.3, 1.2) * (1.6 if self.system == "os" else 1.0)
        self._n += 1
        self.clock.sleep(ms / 1000)
        return Result(status="ok", t_start_ns=t0, t_end_ns=t0 + int(ms * 1e6), columns=[], rows=[], n_rows=0,
                      n_bytes=0, http_status=200)

    def engine_noop(self):
        """TC-CAL-02: the query-engine no-op, the no-op plus a synthetic parse on OS-OPT (the same on ClickHouse)."""
        r = self.noop()
        if self.system == "os":
            extra = _rng("engine", self.system, self._n).uniform(0.4, 0.9)
            self.clock.sleep(extra / 1000)
            r.t_end_ns += int(extra * 1e6)
        return r

    def fresh_noop(self):
        """TC-CAL-01 on a new connection: the no-op plus a synthetic handshake (TCP + TLS)."""
        r = self.noop()
        hs = _rng("handshake", self.system, self._n).uniform(1.5, 3.0) * (1.4 if self.system == "os" else 1.0)
        self.clock.sleep(hs / 1000)
        r.t_end_ns += int(hs * 1e6)
        r.new_conn, r.connect_ms = True, round(hs, 3)
        return r

    def explain(self, text, options=""):
        t0 = self.clock.now_ns()
        if options:                       # G-19: a synthetic index analysis; fault key `text_index_unused`
            plan = "Expression\n  ReadFromMergeTree\n    Indexes:\n      Skip\n        Name: idx_lower_body"
            if not self.cfg.get("text_index_unused"):     # each text index the text filters on (W1, W2: D-364)
                from .. import textidx
                for ix in textidx.indexes_of(text) + textidx.indexes_of(text, "w2"):
                    plan = "Filter column: __text_index_%s_synthetic\n" % ix + plan
            return Result(status="ok", t_start_ns=t0, t_end_ns=t0 + 2_000_000, columns=["explain"],
                          rows=[[ln] for ln in plan.split("\n")], n_rows=plan.count("\n") + 1, n_bytes=len(plan),
                          http_status=200)
        m = re.search(r"--qid:(\S+)", text)
        bad = set(self.cfg.get("explain_fail") or [])
        hit = any(("%s@%s" % (b.split("@")[0], self.system)) == b and b.split("@")[0] in text for b in bad)
        if m and "%s@%s" % (m.group(1), self.system) in bad:
            hit = True
        st = "error" if hit else "ok"
        return Result(status=st, t_start_ns=t0, t_end_ns=t0 + 2_000_000, columns=["plan"],
                      rows=[["fake plan"]] if st == "ok" else [], n_rows=1 if st == "ok" else 0, n_bytes=9,
                      http_status=200 if st == "ok" else 400, error="injected explain failure" if hit else None)

    def independent_ms(self, text, *, timeout_s, query_id):
        """Optional hook: the same request timed by an independent HTTP client (TC-CAL-01 cross-check)."""
        res = self.execute(text, timeout_s=timeout_s, query_id=query_id, capture=False)
        return res.latency_ms * _rng("ind", query_id).uniform(0.99, 1.01)


def make(env, system, lang):
    return FakeBackend(env, system, lang)


# ----------------------------------------------------------------------------------------------------------------
# loaders, telemetry, cold, qualification, storage, streams
SIGNAL = {"logs": "logs", "spans": "spans", "w2": "w2"}
RATE = {"os": 150_000.0, "ch": 1_000_000.0, "cs": 900_000.0}
BYTES_PER_ROW = {"os": {"logs": 55.0, "spans": 48.0, "w2": 40.0}, "ch": {"logs": 30.0, "spans": 26.0, "w2": 25.0},
                 "cs": {"logs": 33.0, "spans": 28.0, "w2": 25.0}}


class FakeLoader:
    def __init__(self, env, system):
        self.env, self.system = env, system
        self.clock = clockmod.make(env)

    def load(self, env, dataset_manifest, target, files, out_dir):
        sig = SIGNAL[target]
        rows = sum(f["rows"] for f in dataset_manifest.get("files", []) if f.get("signal") == sig and
                   (not files or f["path"] in files or any(x.endswith(f["path"]) for x in files)))
        rate = RATE[self.system] * _rng("ing", self.system, target, env.get("_round", 1)).uniform(0.95, 1.05)
        secs = rows / rate
        self.clock.sleep(secs)
        _state(env).setdefault("loaded", {})[(self.system, target, env.get("_targets_key", ""))] = (sig, rows)
        mb = sum(f.get("bytes", 0) for f in dataset_manifest.get("files", []) if f.get("signal") == sig) / 1e6
        return {"rows": rows, "seconds": secs, "rows_per_s": rate, "mb_per_s": mb / secs if secs else 0.0,
                "errors": 0, "rejected": 0, "retries": 0, "time_to_queryable_s": secs + 2.0,
                "time_to_settled_s": secs + (20.0 if self.system == "os" else 8.0), "files": len(files),
                "synthetic": True}

    def row_check(self, env, target, expected: dict) -> dict:
        """The row check reading of a synthetic load: the expected values (fake `identity_fail` takes one row away)."""
        import copy
        knobs, key = env.get("fake") or {}, "%s@%s" % (target, self.system)
        if key in (knobs.get("data_missing") or []):        # D-294: the table or index is not there
            raise RuntimeError("fake %s: %s does not exist" % (self.system, target))
        got = copy.deepcopy(expected)
        if key in (knobs.get("identity_fail") or []):
            got["totals"]["rows"] = int(got["totals"].get("rows", 0)) - 1
        if key in (knobs.get("group_off") or []) and got.get("groups"):   # D-294: one group count off by one
            k = sorted(got["groups"])[0]
            got["groups"][k] = int(got["groups"][k]) + 1
        return got

    def show_create(self, env, target) -> dict:
        """D-294: {node: SHOW CREATE TABLE} of a synthetic ClickHouse load: the statement the loader sends now
        (fake `ddl_differs` writes another ORDER BY)."""
        from ..chschema import database_for
        from ..env import names
        from ..loaders.ch_insert import local_ddl
        knobs, key = env.get("fake") or {}, "%s@%s" % (target, self.system)
        if key in (knobs.get("data_missing") or []):
            raise RuntimeError("fake %s: %s does not exist" % (self.system, target))
        sql = local_ddl(database_for(names(env), self.system, target), target, env, self.system)
        if key in (knobs.get("ddl_differs") or []):
            i = sql.index("ORDER BY")
            sql = sql[:i] + "ORDER BY (Timestamp)" + sql[sql.index("\n", i) if "\n" in sql[i:] else len(sql):]
        return {"fake-%s-1" % self.system: sql}


class FakeTelemetry:
    def __init__(self, env, system):
        self.env, self.system = env, system
        self.clock = clockmod.make(env)
        self.t0 = None
        self.out = None

    def start(self, env, out_dir):
        self.t0, self.out = int(self.clock.wall_s() * 1e9), out_dir

    def stop(self):
        import pyarrow as pa
        import pyarrow.parquet as pq
        t1 = int(self.clock.wall_s() * 1e9)
        n = max(1, int((t1 - self.t0) / 1e9) + 1)
        step = max(1, n // 2000)
        ts = list(range(self.t0, self.t0 + n * 10**9, step * 10**9))
        r = _rng("tel", self.system, self.t0)
        tbl = pa.table({"ts_ns": ts, "host": ["fake-%s-1" % self.system] * len(ts),
                        "cpu_pct": [r.uniform(10, 60) for _ in ts], "interval_s": [float(step)] * len(ts),
                        "role": ["sut"] * len(ts)})
        d = os.path.join(self.out, "telemetry")
        os.makedirs(d, exist_ok=True)
        pq.write_table(tbl, os.path.join(d, "host.parquet"))
        cl = pa.table({"ts_ns": ts, "host": ["fake-client"] * len(ts), "cpu_pct": [r.uniform(5, 30) for _ in ts],
                       "interval_s": [float(step)] * len(ts), "role": ["client"] * len(ts)})
        pq.write_table(cl, os.path.join(d, "client.parquet"))


class FakeColdCycler:
    def __init__(self, env):
        self.env = env
        self.clock = clockmod.make(env)

    def cycle(self, env, system, out_dir):
        secs = 1800.0 if system == "os" else 300.0
        self.clock.sleep(secs)
        ok = "G-16" not in ((env.get("fake") or {}).get("qualify_fail") or [])
        return {"system": system, "nodes": 3, "cycle_s": secs, "uptime_reset": ok, "cache_dropped": ok,
                "health": "green", "synthetic": True}


def qualify(env, test_id, system, params, out_dir):
    bad = set((env.get("fake") or {}).get("qualify_fail") or [])
    st = "fail" if test_id in bad else "pass"
    ev = {"status": st, "test": test_id, "system": system, "synthetic": True}
    if test_id == "G-01":
        from ..targets import defaults as target_defaults
        t = target_defaults()
        ev.update(versions={"os": "%s (fake)" % t["os_engine_version"], "ch": "%s (fake)" % t["ch_version"]},
                  update_pending=False)
    elif test_id == "G-04":
        ev.update(health="green", nodes=3, primaries_started=True)
    elif test_id == "G-08":
        ev.update(start_times={"node-1": 1, "node-2": 1, "node-3": 1})
    elif test_id == "G-17":
        ev.update(invariants={"I-%d" % i: "pass" for i in range(1, 7)})
    elif test_id.startswith("TC-ENV"):
        ev.update(nodes=["fake-ch-1", "fake-ch-2", "fake-ch-3"], spread=0.02)
    return ev


def storage(env, system, targets):
    """TC-STO-01 on the fake backend: synthetic raw responses (BYTES_PER_ROW) through the same record builders as the
    real reader (obench.loaders.sizes), so every check and report path runs. Knobs (env `fake`): `sto_rows_off`
    [target@system] one row fewer than the manifest; `sto_unreadable` [target@system] the size not readable;
    `sto_stats_differ` [target@os] _stats one byte more than _cat/indices."""
    from ..loaders import sizes
    knobs = env.get("fake") or {}
    loaded = _state(env).get("loaded", {})
    man = env.get("_dataset_manifest") or {}

    def rows_of(t):
        rows = 0
        for (s, tt, _k), (_sig, n) in loaded.items():
            if s == system and tt == t:
                rows = n
        if not rows:  # storage read without a load in this process (e.g. a reused load): rows from the manifest
            rows = int(((man.get("checksums") or {}).get(SIGNAL[t]) or {}).get("count", 0))
        if "%s@%s" % (t, system) in (knobs.get("sto_rows_off") or []):
            rows -= 1
        return rows
    out = {}
    if system == "os":
        cat, segs, stats = [], [], {"indices": {}}
        for t in targets:
            ix, n = "obench-%s-fake" % t, rows_of(t)
            b = int(n * BYTES_PER_ROW[system][t])
            un = "%s@os" % t in (knobs.get("sto_unreadable") or [])
            cat.append({"index": ix, "health": "green", "status": "open", "pri": "6", "rep": "0", "docs.count": str(n),
                        "docs.deleted": "0", "store.size": None if un else str(b), "pri.store.size": str(b),
                        "creation.date.string": "2026-01-01T00:00:00.000Z"})
            tb = b + (1 if "%s@os" % t in (knobs.get("sto_stats_differ") or []) else 0)
            stats["indices"][ix] = {"primaries": {"store": {"size_in_bytes": b}, "docs": {"count": n}},
                                    "total": {"store": {"size_in_bytes": tb}, "docs": {"count": n},
                                              "merges": {"current": 0}, "segments": {"count": 12}}}
            segs += [{"index": ix, "prirep": "p", "size": str(b // 12 + (b % 12 if i == 0 else 0))} for i in range(12)]
            out[t] = sizes.os_index(ix, cat, stats, segs, n)
        tot = sum(int(c["pri.store.size"]) for c in cat)
        alloc = [{"node": "fake-os-%d" % i, "disk.indices": str(tot // 3 + (tot % 3 if i == 0 else 0)), "shards": "4"}
                 for i in range(3)]
        dom = sizes.os_domain(alloc, [{"index": c["index"], "store.size": c["pri.store.size"]} for c in cat],
                              [c["index"] for c in cat], {"value": None, "note": "not readable: fake backend"})
        return {"targets": out, "domain": dom, "read_at": "2026-01-01T00:00:00Z", "synthetic": True}
    for t in targets:
        n = rows_of(t)
        b = int(n * BYTES_PER_ROW[system][t])
        un = "%s@%s" % (t, system) in (knobs.get("sto_unreadable") or [])
        per = {} if un else {"fake-ch-%d" % i: [4, n // 3 + (n % 3 if i == 0 else 0), b // 3 + (b % 3 if i == 0 else 0),
                                                 int(b * 0.9) // 3, b * 6 // 3, b // 10 // 3, b // 3, b // 100 // 3,
                                                 1000] for i in range(1, 4)}
        tabs = {k: [v[1], v[2]] for k, v in per.items()}
        out[t] = sizes.ch_table("obench_fake.%s_local" % t, per, tabs, n)
    return {"targets": out, "cluster": sizes.ch_cluster([[i, 1, "fake-ch-%d" % i] for i in range(1, 4)], "obench"),
            "read_at": "2026-01-01T00:00:00Z", "synthetic": True}


class FakeStream:
    def __init__(self, env, system):
        self.env, self.system = env, system
        self.clock = clockmod.make(env)
        self.rows_per_s = 0
        self.t0 = None

    def start(self, target, rows_per_s, out_dir):
        self.rows_per_s, self.t0 = rows_per_s, self.clock.now_ns()

    def marker(self, target, marker_id, ts_iso=None):
        """-> the marker's trace id (32 hex digits, as the real stream returns)."""
        import hashlib
        tid = hashlib.md5(("%s|%s" % (self.system, marker_id)).encode()).hexdigest()
        lag = _rng("lag", self.system, marker_id).uniform(10.0, 15.0) if self.system == "os" else \
            _rng("lag", self.system, marker_id).uniform(0.3, 2.5)
        _state(self.env)["markers"].setdefault(self.system, {})[tid] = self.clock.wall_s() + lag
        return tid

    def stop(self):
        secs = (self.clock.now_ns() - self.t0) / 1e9 if self.t0 else 0.0
        return {"rows": int(self.rows_per_s * secs), "seconds": secs, "rows_per_s": self.rows_per_s, "rejected": 0,
                "errors": 0, "lag_s_max": 1.0, "synthetic": True}


def fake_env(catalog_dir=None, manifest_path=None) -> dict:
    """A complete fake env.json (shape of the deploy output, no AWS)."""
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    man = manifest_path or os.path.join(root, "samples", "S.manifest.json")
    xs = os.path.join(root, "samples", "xs", "manifest.json")
    return {"kind": "fake", "clock": "virtual", "run_id": None, "account": "000000000000", "region": "us-west-2",
            "os_size_limit": 2000, "clients": [{"name": "cli-a"}, {"name": "cli-b"}],
            "datasets": {"S": {"manifest": man, "root": "fake://datasets/S"},
                         "M": {"manifest": man, "root": "fake://datasets/M"},
                         "L": {"manifest": man, "root": "fake://datasets/L"},
                         "XS": {"manifest": xs, "root": "fake://datasets/XS"}},
            "prices": {"os": 5.94, "ch": 3.29}, "catalog_dir": catalog_dir,
            "archive": None, "profiles": {"cold": {"profile": "cold"}}, "synthetic": True}
