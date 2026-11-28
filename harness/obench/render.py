# SPDX-License-Identifier: Apache-2.0
"""Render catalog templates into executable texts with rotated literals (queries/catalog/params.yaml).

Rotation rule (params.yaml `rotation`): iteration i of query q in round r uses pool element (h(q, r) + i) mod size for
each parameter and window offset i mod len(offsets). Both engines get the same literal sequence. First-run and cold
executions use reserved pool elements that hot, validation and sweep executions never use.

Unique texts (D-94, params.yaml `unique_texts`): a serial or validation execution names its block (the test id, or
`<test id>:<pass>`); its window is then moved (or widened) by a per-execution number of seconds, so no such execution
repeats a time window, and therefore a text, already run on the load. Open-loop requests (sweeps, holds, peaks,
dashboards, the soak and the light streams) name no block: they pass their per-query sequence number as
`shift_index`, so request n of a query takes window offset n mod len(offsets) with its end moved 1 + n // len(offsets)
seconds earlier. A text can recur across steps (about 12 x shift_max_s windows per query) but rarely within one.
Alert evaluations keep the window end pinned to their evaluation time.

Windowed pools (D-98, pool spec `by`): an element is valid for a time interval, and an execution picks among the
elements valid for its own window.
"""
from __future__ import annotations

import calendar
import hashlib
import json
import re
import time
from dataclasses import dataclass, field

PLACEHOLDER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
PURPOSES = ("hot", "warmup", "val", "sweep", "first_run", "cold", "probe")
RESERVED = ("first_run", "cold")


class RenderError(ValueError):
    pass


def parse_duration(s) -> int:
    if isinstance(s, (int, float)):
        return int(s)
    m = re.fullmatch(r"\s*(\d+)\s*([smhd])\s*", str(s))
    if not m:
        raise RenderError("bad duration %r" % s)
    return int(m.group(1)) * UNITS[m.group(2)]


def parse_ts(s: str) -> int:
    s = s.replace("T", " ").rstrip("Z")
    return calendar.timegm(time.strptime(s, "%Y-%m-%d %H:%M:%S"))


def fmt_ts(epoch_s: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(epoch_s))


def h(qid: str, round_no: int) -> int:
    return int(hashlib.sha256(("%s|%d" % (qid, round_no)).encode()).hexdigest()[:15], 16)


def _value(x):
    return x["value"] if isinstance(x, dict) and "value" in x else x


@dataclass
class Pools:
    """Literal pools for one dataset: params.yaml `pools` resolved against a pools.json document.

    A pool's `exclude` lists values of the document it never draws (hot or reserved).
    pools.json shape: {"<key>": [value | {"value": v, "rows": n}, ...], ..., "reserved": {"first_run": {"<key>": [...]},
    "cold": {"<key>": [...]}}}. When `reserved` is absent, the last element of each pool is reserved for first-run and
    the second-last for cold, and rotation uses the rest (so the reservation is still disjoint and deterministic)."""
    spec: dict
    doc: dict
    _cache: dict = field(default_factory=dict)

    @classmethod
    def from_file(cls, spec: dict, path: str) -> "Pools":
        with open(path, encoding="utf-8") as f:
            return cls(spec, json.load(f))

    def _source(self, name):
        sp = self.spec.get(name)
        if sp is None:
            raise RenderError("parameter %r has no pool in params.yaml" % name)
        return sp

    def lists(self, name):
        if name in self._cache:
            return self._cache[name]
        sp = self._source(name)
        if "values" in sp:
            full = [_value(v) for v in sp["values"]]
            key = None
        else:
            key = sp["source"].split("#", 1)[1]
            if key not in self.doc:
                raise RenderError("pools document has no %r (parameter %s)" % (key, name))
            full = [_value(v) for v in self.doc[key]]
            # `exclude`: values of the pools document that the queries must not draw (left out before `size`)
            full = [v for v in full if v not in set(sp.get("exclude") or [])]
            if "size" in sp:
                full = full[: int(sp["size"]) + 2] if "reserved" not in self.doc else full[: int(sp["size"])]
        if not full:
            raise RenderError("pool for %r is empty" % name)
        res = self.doc.get("reserved") or {}
        if key is not None and res:
            out = {"hot": full}
            for r in RESERVED:
                out[r] = [v for v in (_value(x) for x in (res.get(r) or {}).get(key, []))
                          if v not in set(sp.get("exclude") or [])] or full[-1:]
        elif len(full) >= 3:
            out = {"hot": full[:-2], "first_run": [full[-1]], "cold": [full[-2]]}
        else:  # tiny pools (e.g. slow_ns with 3 values): reuse, flagged in the literal record
            out = {"hot": full, "first_run": full[-1:], "cold": full[:1], "shared": True}
        self._cache[name] = out
        return out

    def by(self, name) -> str | None:
        sp = self.spec.get(name) or {}
        return sp.get("by")

    def windowed(self, name, label: str | None, t0: int, t1: int, purpose: str) -> list:
        """Elements of a windowed pool valid for one execution window (D-98). Shapes in pools.json:
        by offset:  {"<key>": {"0d": [v, ...], "1d": [...]}}, the list of the window's offset label;
        by within / overlap: {"<key>": [{"value": v, "from": "<ts>", "to": "<ts>"}, ...]}, the elements whose
        interval covers ([from, to] contains [t0, t1]) or overlaps the window."""
        sp = self._source(name)
        key = sp["source"].split("#", 1)[1]
        if key not in self.doc:
            raise RenderError("pools document has no %r (parameter %s)" % (key, name))
        doc = self.doc[key]
        res = (self.doc.get("reserved") or {})
        if sp["by"] == "offset":
            if purpose in RESERVED:
                rv = [_value(v) for v in (res.get(purpose) or {}).get(sp.get("reserved_key", "trace_ids"), [])]
                if rv:
                    return rv
            seq = [_value(v) for v in (doc.get(label) or [])]
            if "size" in sp:
                seq = seq[: int(sp["size"])]
            if not seq:
                raise RenderError("pool %s has no elements for window offset %s" % (key, label))
            return seq
        out = []
        rate = self._rates(sp, doc)
        for e in doc:
            a, b = parse_ts(e["from"]), parse_ts(e["to"])
            ok = (a <= t0 and t1 <= b) if sp["by"] == "within" else (a < t1 and t0 < b)
            if ok and rate is not None:
                # `density`: the element's rows expected inside the window, at its value's average rate over the
                # union of its intervals, must reach min_rows
                v = _value(e)
                ok = rate.get(v, 0.0) * (min(b, t1) - max(a, t0)) >= float(sp["density"]["min_rows"])
            if ok:
                out.append(_value(e))
        return out

    def _rates(self, sp, doc) -> dict | None:
        """`density` of a windowed pool: {value: rows per second}, the rows of each value counted by the pools document
        key `density.source` ({value: {"error_rows": n}}, pools.json#severity_error_share) divided by the seconds the
        union of that value's intervals covers. None when the pool has no `density`, or when the document has no such
        key (a dataset generated before obgen wrote it): the pool then keeps the overlap rule alone."""
        dn = sp.get("density")
        if not dn:
            return None
        key = dn["source"].split("#", 1)[1]
        rows = self.doc.get(key)
        if not isinstance(rows, dict):
            return None
        spans = {}
        for e in doc:
            spans.setdefault(_value(e), []).append((parse_ts(e["from"]), parse_ts(e["to"])))
        out = {}
        for v, iv in spans.items():
            covered, end = 0, None
            for a, b in sorted(iv):
                if end is None or a > end:
                    covered += b - a
                    end = b
                elif b > end:
                    covered += b - end
                    end = b
            n = (rows.get(v) or {}).get(dn.get("field", "error_rows"), 0)
            out[v] = float(n) / covered if covered > 0 else 0.0
        return out

    def pick(self, name, qid, round_no, i, purpose, window=None):
        """window: (offset label, t0, t1) of the execution, needed by windowed pools."""
        if self.by(name):
            if window is None:
                raise RenderError("parameter %s needs the execution window" % name)
            seq = self.windowed(name, window[0], window[1], window[2], purpose)
            if not seq:
                raise RenderError("pool for %s has no element valid for %s .. %s" % (name, fmt_ts(window[1]),
                                                                                   fmt_ts(window[2])))
            return seq[(h(qid + ":" + name, round_no) + i) % len(seq)]
        ls = self.lists(name)
        kind = purpose if purpose in RESERVED else "hot"
        seq = ls[kind]
        return seq[(h(qid + ":" + name, round_no) + i) % len(seq)]


@dataclass
class RenderContext:
    params: dict                      # params.yaml
    pools: Pools
    targets: dict                     # os_logs, os_spans, clickhouse_database, clickstack_database
    os_size_limit: int = 10000
    ranks: dict = field(default_factory=dict)   # D-94: query id -> rank (catalog ids sorted, then plan extras)

    @property
    def dataset_end(self) -> int:
        return parse_ts(self.params["dataset_end"])

    @property
    def dataset_start(self) -> int:
        return self.dataset_end - parse_duration(self.params.get("dataset_days", "7d"))


def _offset_label(off_s: int) -> str:
    return ("%dd" % (off_s // 86400)) if off_s % 86400 == 0 else ("%dh" % (off_s // 3600) if off_s % 3600 == 0
                                                                  else "%dm" % (off_s // 60))


def block_layout(params: dict) -> tuple:
    """D-94: ({block: (base, size)}, slots per query) from params.yaml `unique_texts.blocks`."""
    blocks = ((params.get("unique_texts") or {}).get("blocks") or {})
    out, base = {}, 0
    for name, size in blocks.items():
        out[str(name)] = (base, int(size))
        base += int(size)
    return out, base


def unique_index(q, i: int, block: str, ctx) -> int:
    """D-94 execution number u of iteration i of block `block` for query q on a load (unique per load)."""
    layout, slots = block_layout(ctx.params)
    if block not in layout:
        raise RenderError("block %r is not in params.yaml unique_texts.blocks" % block)
    base, size = layout[block]
    if not 0 <= i < size:
        raise RenderError("%s: iteration %d outside block %s (%d slots per query)" % (q.id, i, block, size))
    if q.id not in ctx.ranks:
        raise RenderError("%s has no rank for unique texts" % q.id)
    return ctx.ranks[q.id] * slots + base + i


def window_bounds(q, wspec: dict, k: int, u: int | None, ctx) -> tuple:
    """(t0, t1) of window offset k, moved for execution number u (D-94; None: the unshifted grid window)."""
    length = parse_duration(wspec["length"])
    offsets = [parse_duration(o) for o in wspec["offsets"]]
    t1 = ctx.dataset_end - offsets[k]
    t0 = t1 - length
    if u is None:
        return t0, t1
    rest = u // len(offsets)
    smax = int(wspec.get("shift_max_s", 899))
    widen = any(ctx.pools.by(p) == "offset" for p in q.params if p in (ctx.pools.spec or {}))
    if widen:                                   # the window keeps every element of its offset pool
        t0 -= 1 + rest
    else:
        s, extra = 1 + rest % smax, rest // smax
        t1 -= s
        t0 = t1 - length - extra
    if t0 < ctx.dataset_start:                   # a 7-day window: both ends move inside the data instead
        s, extra = 1 + rest % smax, rest // smax
        t1 = ctx.dataset_end - offsets[k] - s
        t0 = max(ctx.dataset_start, t1 - length) + extra
    if not ctx.dataset_start <= t0 < t1 <= ctx.dataset_end:
        raise RenderError("%s: shifted window %s .. %s leaves the data" % (q.id, fmt_ts(t0), fmt_ts(t1)))
    return t0, t1


def _execution_number(q, i, block, t1_epoch, shift_index, ctx):
    if t1_epoch is not None:
        return None
    if block is not None:
        return unique_index(q, i, block, ctx)
    return int(shift_index) if shift_index is not None else None


def window_shift_s(q, shift_index: int, ctx: RenderContext, window: str | None = None) -> int:
    """Seconds an open-loop request's window end moved earlier than its grid window (literals with shift_index);
    for a window widened at its start instead (offset pools, D-98), the seconds its start moved."""
    wspec = (ctx.params.get("windows") or {}).get(window or q.window)
    if wspec is None:
        raise RenderError("window %r of %s is not in params.yaml" % (window or q.window, q.id))
    k = int(shift_index) % len(wspec["offsets"])
    g0, g1 = window_bounds(q, wspec, k, None, ctx)
    t0, t1 = window_bounds(q, wspec, k, int(shift_index), ctx)
    return int(g1 - t1) if g1 != t1 else int(g0 - t0)


def literals(q, round_no: int, i: int, purpose: str, ctx: RenderContext, window: str | None = None,
             t1_epoch: int | None = None, extra: dict | None = None, block: str | None = None,
             shift_index: int | None = None) -> dict:
    """Literal values for one execution. Keys: every ${name} the templates of q can use.
    t1_epoch pins the window end (alert evaluations); extra adds executor-supplied values (freshness markers) over
    the query's own `literals` defaults. block (D-94): the execution's unique-text block; its window is then moved by
    the execution number so the text is not repeated on the load. shift_index (D-94, open-loop requests, used only
    without block and t1_epoch): the request's sequence number, used as the execution number with no block
    accounting."""
    if purpose not in PURPOSES:
        raise RenderError("unknown purpose %r" % purpose)
    win = window or q.window
    wspec = (ctx.params.get("windows") or {}).get(win)
    if wspec is None:
        raise RenderError("window %r of %s is not in params.yaml" % (win, q.id))
    length = parse_duration(wspec["length"])
    offsets = [parse_duration(o) for o in wspec["offsets"]]
    u = _execution_number(q, i, block, t1_epoch, shift_index, ctx)
    j = i if u is None else u
    # first-run and cold use the offsets from the end of the list, hot/val from the start: disjoint where possible
    # (D-94: an execution number is unique already, so its offset is u mod len(offsets) for every purpose)
    k = (len(offsets) - 1 - (j % len(offsets))) if purpose in RESERVED and u is None else (j % len(offsets))
    if purpose in RESERVED and any(ctx.pools.by(p) == "offset" for p in q.params if p in (ctx.pools.spec or {})):
        k = offsets.index(0) if 0 in offsets else k     # reserved trace ids belong to the 24 h window ending at the dataset end
    if t1_epoch is None:
        t0, t1 = window_bounds(q, wspec, k, u, ctx)
    else:
        t1 = int(t1_epoch)
        t0 = t1 - length
    wnd = (_offset_label(offsets[k]), t0, t1)
    lit = {"t0": fmt_ts(t0), "t1": fmt_ts(t1), "t0_m5": fmt_ts(t0 - 300), "window": win,
           "os_size_limit": str(ctx.os_size_limit)}
    lit.update({k2: str(v) for k2, v in ctx.targets.items()})
    for p in q.params:
        if p in ("window", "os_size_limit"):
            continue
        v = ctx.pools.pick(p, q.id, round_no, i, purpose, window=wnd)
        lit[p] = str(v)
        if p == "phrase":
            parts = str(v).split(" ")
            lit["phrase_t1"], lit["phrase_t2"] = parts[0], parts[-1]
        names = (ctx.pools.spec.get(p) or {}).get("parts")
        if names:                   # a paired element "a|b" (W2 pools): its parts are literals of their own
            vals = str(v).split("|")
            if len(vals) != len(names):
                raise RenderError("%s: element %r of %s does not have the parts %s" % (q.id, v, p, names))
            lit.update(zip(names, vals))
    lit.update({k2: str(v) for k2, v in ((q.meta or {}).get("literals") or {}).items()})
    lit.update({k2: str(v) for k2, v in (extra or {}).items()})
    return lit


def expand(text: str, values: dict, macros: dict | None = None) -> str:
    macros = macros or {}
    for _ in range(5):  # macros may reference other placeholders; bounded depth
        new = PLACEHOLDER.sub(lambda m: macros[m.group(1)] if m.group(1) in macros else m.group(0), text)
        if new == text:
            break
        text = new

    def sub(m):
        name = m.group(1)
        if name not in values:
            raise RenderError("unresolved placeholder ${%s}" % name)
        return values[name]
    return PLACEHOLDER.sub(sub, text)


def render(q, system: str, lang: str, lit: dict) -> str:
    t = q.text(system, lang)
    if t is None:
        raise RenderError("%s has no %s/%s text" % (q.id, system, lang))
    out = expand(t, lit, q.macros).strip()
    if system == "os" and lang == "ppl" and lit.get("os_logs") and lit.get("os_logs_layout"):
        from .oslayout import RENDERED, layout_text
        if lit["os_logs_layout"] in RENDERED:
            out = layout_text(out, lit["os_logs"], lit["os_logs_layout"])      # D-303, D-314, D-347, D-367, D-375
    return out


def literal_key(lit: dict) -> str:
    """Stable short id of a literal set (for requests.parquet and the report)."""
    keys = sorted(k for k in lit if not k.startswith("os_") and k not in ("clickhouse_database", "clickstack_database",
                                                                         "w2_database"))
    return hashlib.sha256(json.dumps({k: lit[k] for k in keys}, sort_keys=True).encode()).hexdigest()[:12]


def exact_reference(ch_text: str) -> str:
    """ClickHouse text with the default approximate functions replaced by the exact ones (D-25)."""
    t = re.sub(r"\bquantile\(", "quantileExact(", ch_text)
    t = re.sub(r"\bquantiles\(", "quantilesExact(", t)
    return re.sub(r"\buniq\(", "uniqExact(", t)


QUANTILE_LEVEL = re.compile(r"\bquantile\(\s*(0?\.\d+|1(?:\.0*)?|0)\s*\)\(")


def band_width(level: float) -> float:
    """Half-width of the rank band of a percentile level (D-25): one percentile point, and at most half the distance
    to either end (p99: 0.5 points)."""
    return min(0.01, (1.0 - level) / 2.0, level / 2.0)


def band_references(ch_text: str):
    """The exact reference texts at the lower and upper edge of the rank band of every `quantile(level)(` in the
    ClickHouse text (`quantileExact(level -/+ width)(`), or None when the text has no single-level quantile."""
    if not QUANTILE_LEVEL.search(ch_text):
        return None

    def edge(sign):
        def sub(mo):
            lv = float(mo.group(1))
            return "quantileExact(%s)(" % repr(round(lv + sign * band_width(lv), 6))
        return exact_reference(QUANTILE_LEVEL.sub(sub, ch_text))
    return edge(-1), edge(1)


def needs_reference(eq: dict) -> bool:
    rules = [eq.get("rule")] + list((eq.get("metrics") or {}).values())
    return any(r in ("percentile", "distinct", "topn_by_approx_metric") for r in rules) or eq.get("tolerance") == "percentile"
