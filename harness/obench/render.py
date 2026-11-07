# SPDX-License-Identifier: Apache-2.0
"""Render catalog templates into executable texts with rotated literals (queries/catalog/params.yaml).

Rotation rule (params.yaml `rotation`): iteration i of query q in round r uses pool element (h(q, r) + i) mod size for
each parameter and window offset i mod len(offsets). Both engines get the same literal sequence. First-run and cold
executions use reserved pool elements that hot, validation and sweep executions never use.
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
            if "size" in sp:
                full = full[: int(sp["size"]) + 2] if "reserved" not in self.doc else full[: int(sp["size"])]
        if not full:
            raise RenderError("pool for %r is empty" % name)
        res = self.doc.get("reserved") or {}
        if key is not None and res:
            out = {"hot": full}
            for r in RESERVED:
                out[r] = [_value(v) for v in (res.get(r) or {}).get(key, [])] or full[-1:]
        elif len(full) >= 3:
            out = {"hot": full[:-2], "first_run": [full[-1]], "cold": [full[-2]]}
        else:  # tiny pools (e.g. slow_ns with 3 values): reuse, flagged in the literal record
            out = {"hot": full, "first_run": full[-1:], "cold": full[:1], "shared": True}
        self._cache[name] = out
        return out

    def pick(self, name, qid, round_no, i, purpose):
        ls = self.lists(name)
        kind = purpose if purpose in RESERVED else "hot"
        seq = ls[kind]
        return seq[(h(qid + ":" + name, round_no) + i) % len(seq)]


@dataclass
class RenderContext:
    params: dict                      # params.yaml
    pools: Pools
    targets: dict                     # os_logs, os_spans, os_qlogs, clickhouse_database
    os_size_limit: int = 10000

    @property
    def dataset_end(self) -> int:
        return parse_ts(self.params["dataset_end"])


def literals(q, round_no: int, i: int, purpose: str, ctx: RenderContext, window: str | None = None,
             t1_epoch: int | None = None, extra: dict | None = None) -> dict:
    """Literal values for one execution. Keys: every ${name} the templates of q can use.
    t1_epoch pins the window end (alert evaluations); extra adds executor-supplied values (freshness markers) over
    the query's own `literals` defaults."""
    if purpose not in PURPOSES:
        raise RenderError("unknown purpose %r" % purpose)
    win = window or q.window
    wspec = (ctx.params.get("windows") or {}).get(win)
    if wspec is None:
        raise RenderError("window %r of %s is not in params.yaml" % (win, q.id))
    length = parse_duration(wspec["length"])
    offsets = [parse_duration(o) for o in wspec["offsets"]]
    # first-run and cold use the offsets from the end of the list, hot/val from the start: disjoint where possible
    k = (len(offsets) - 1 - (i % len(offsets))) if purpose in RESERVED else (i % len(offsets))
    t1 = ctx.dataset_end - offsets[k] if t1_epoch is None else int(t1_epoch)
    t0 = t1 - length
    lit = {"t0": fmt_ts(t0), "t1": fmt_ts(t1), "t0_m5": fmt_ts(t0 - 300), "window": win,
           "os_size_limit": str(ctx.os_size_limit)}
    lit.update({k2: str(v) for k2, v in ctx.targets.items()})
    for p in q.params:
        if p in ("window", "os_size_limit"):
            continue
        v = ctx.pools.pick(p, q.id, round_no, i, purpose)
        lit[p] = str(v)
        if p == "phrase":
            parts = str(v).split(" ")
            lit["phrase_t1"], lit["phrase_t2"] = parts[0], parts[-1]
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
    return expand(t, lit, q.macros).strip()


def literal_key(lit: dict) -> str:
    """Stable short id of a literal set (for requests.parquet and the report)."""
    keys = sorted(k for k in lit if not k.startswith("os_") and k != "clickhouse_database")
    return hashlib.sha256(json.dumps({k: lit[k] for k in keys}, sort_keys=True).encode()).hexdigest()[:12]


def exact_reference(ch_text: str) -> str:
    """ClickHouse text with the default approximate functions replaced by the exact ones (D-25)."""
    t = re.sub(r"\bquantile\(", "quantileExact(", ch_text)
    t = re.sub(r"\bquantiles\(", "quantilesExact(", t)
    return re.sub(r"\buniq\(", "uniqExact(", t)


def needs_reference(eq: dict) -> bool:
    rules = [eq.get("rule")] + list((eq.get("metrics") or {}).values())
    return any(r in ("percentile", "distinct", "topn_by_approx_metric") for r in rules) or eq.get("tolerance") == "percentile"
