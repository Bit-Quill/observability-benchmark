# SPDX-License-Identifier: Apache-2.0
"""D-406: the independent check of the combined summary page (obench.report.combined).

A second implementation that shares no code with the generator: from the raw unit records it recomputes the value of
every number on the page (the manifest: data-k, data-v, text) and checks that the value equals its recomputation
(relative 1e-9) and that the text is that value rounded as shown. From each run's merged report it takes only the
scoring decisions (scored queries, exclusions, catalog `unscored`, each query's verdict and ratio interval), the
recorded OpenSearch cluster settings and the declared prices. A key it does not know is a difference, so every new
kind of number needs a recomputation here.

    check(numbers, raw_root, runs, live=None, files=None) -> {checked, diffs: [...], keys}

With `files` (the page's list of the raw files it read: path -> bytes, SHA-256) every listed file is checked on disk,
and the file counts on the page are recomputed: a file under an attempt directory the unit's manifest does not count
is an earlier attempt's. The time of the stacks' re-read is recomputed from the readers' own read times.
"""
from __future__ import annotations

import io
import json
import math
import os
import re
from decimal import Decimal, ROUND_HALF_UP

import numpy as np

# D-408: an OpenSearch index (or, at the re-read, a primary shard) is named when its store exceeds its live segments
# by more than this many bytes
EXTRA_LIMIT = 10 ** 7
VERDICT = {"lower latency: ch": "ch", "lower latency: os": "os", "no measurable difference": "nd"}
SFX = {"os": "os", "ch": "cs"}


def _load(p):
    with open(p, "rb") as f:
        return json.loads(f.read())


def _counted(rdir, unit):
    m = _load(os.path.join(rdir, unit, "manifest.json"))
    return os.path.join(rdir, unit, "a%d" % m["current"]), m


def _rows(d):
    import pyarrow.parquet as pq
    with open(os.path.join(d, "requests.parquet"), "rb") as f:
        return pq.read_table(io.BytesIO(f.read())).to_pylist()


def _gm(xs):
    xs = list(xs)
    return math.exp(sum(math.log(x) for x in xs) / len(xs))


def _r1(v):
    return Decimal(v).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


def _os_live(v):
    """D-467, written again here: an OpenSearch table counts its live segments (the store when none were read)."""
    seg = v.get("segments") or {}
    return sum(d["bytes"] for d in seg.values()) if seg else (v.get("bytes") or 0)


class Run:
    """One run's numbers recomputed from its raw records (and its report's scoring decisions)."""

    def __init__(self, raw_root, r):
        self.r = r
        self.dir = os.path.join(raw_root, r["stack"], "conductor", r["run"])
        rep = _load(r["report"])
        self.rep = rep
        r0 = rep["runs"][0]
        unsc = set((rep.get("catalog") or {}).get("unscored") or {})
        failed = set((r0.get("excluded") or {}).get("failed") or [])
        self.ans = list((r0.get("excluded") or {}).get("answers") or [])
        self.failed = sorted(failed)
        self.hot, self.fail, self.first = {"os": {}, "ch": {}}, {"os": {}, "ch": {}}, {"os": {}, "ch": {}}
        for s in ("os", "ch"):
            d, _ = _counted(self.dir, "r1-TC-SER-01-" + SFX[s])
            for x in _rows(d):
                if x["purpose"] == "hot":
                    if x["status"] == "ok":
                        self.hot[s].setdefault(x["qid"], []).append(x["latency_ms"])
                    else:
                        self.fail[s].setdefault(x["qid"], []).append(x)
            d, _ = _counted(self.dir, "r1-TC-SER-02-" + SFX[s])
            for x in _rows(d):
                if x["purpose"] == "first_run" and x["status"] == "ok":
                    self.first[s][x["qid"]] = x["latency_ms"]
        mq = (rep.get("merged") or {}).get("queries") or {}
        self.sc = [q for q in r0.get("scored_ids") or [] if q not in failed and q not in unsc and q in mq and
                   self.hot["os"].get(q) and self.hot["ch"].get(q)]
        blk = ((rep.get("summary") or {}).get("runs") or {}).get(r["run"], {}).get("queries") or {}
        self.verdict = {q: VERDICT.get((blk.get(q) or {}).get("reading")) for q in blk}
        self.ci = {q: ((blk.get(q) or {}).get("lo"), (blk.get(q) or {}).get("hi")) for q in blk}
        self.nc = {}
        p = os.path.join(self.dir, "r1-TC-SER-04-cs")
        if os.path.isdir(p):
            d, _ = _counted(self.dir, "r1-TC-SER-04-cs")
            for x in _rows(d):
                if x["purpose"] == "hot" and x["status"] == "ok":
                    self.nc.setdefault(x["qid"], []).append(x["latency_ms"])
        self.over = {}
        for s in ("os", "ch"):
            u = "r1-TC-SER-06-" + SFX[s]
            if os.path.isdir(os.path.join(self.dir, u)):
                d, _ = _counted(self.dir, u)
                self.over[s] = _load(os.path.join(d, "result.json")).get("queries") or {}
        self.aa = {}
        for s in ("os", "ch"):
            u = "r1-TC-AA-01-" + SFX[s]
            if os.path.isdir(os.path.join(self.dir, u)):
                d, _ = _counted(self.dir, u)
                self.aa[s] = _load(os.path.join(d, "result.json")).get("drift_p90")
        self.cal = {}
        for s in ("os", "ch"):
            u = "r1-TC-CAL-02-" + SFX[s]
            if os.path.isdir(os.path.join(self.dir, u)):
                d, _ = _counted(self.dir, u)
                self.cal[s] = _load(os.path.join(d, "result.json")).get("kinds") or {}
        self.ing, self.sto = {}, {}
        for s in ("os", "ch"):
            d, _ = _counted(self.dir, "r1-TC-ING-01-" + SFX[s])
            self.ing[s] = _load(os.path.join(d, "result.json"))
            d, _ = _counted(self.dir, "r1-TC-STO-01-" + SFX[s])
            self.sto[s] = _load(os.path.join(d, "result.json"))

    def med(self, s, q):
        return float(np.median(self.hot[s][q]))

    def pctl(self, s, q, p):
        return float(np.percentile(np.asarray(self.hot[s][q], float), p))

    def ratio(self, q):
        return self.med("os", q) / self.med("ch", q)

    def overall(self, extra=()):
        return _gm([self.ratio(q) for q in list(self.sc) + list(extra)])

    def gm(self, s):
        return _gm([self.med(s, q) for q in self.sc])

    def thr(self):
        return max([0.05] + [v for v in self.aa.values() if v is not None])

    def tbytes(self, s, t):
        v = self.sto[s]["targets"][t]
        if s == "os":
            return _os_live(v)
        return v.get("bytes_on_disk") or v.get("bytes")

    def total(self, s):
        return sum(self.tbytes(s, t) for t in self.sto[s]["targets"])

    def pq(self, t=None):
        ds = self.sto["os"].get("dataset") or {}
        return ds[t]["manifest_bytes"] if t else sum(v["manifest_bytes"] for v in ds.values())

    def prows(self, t):
        return (self.sto["os"].get("dataset") or {})[t]["manifest_rows"]

    def os_seg(self, t):
        v = self.sto["os"]["targets"][t]
        return v["pri_store_bytes"], v["segments"]["primary"]["bytes"]

    def settings(self):
        c = list(((self.rep.get("systems") or {}).get("os_cluster_settings") or {}).values())[0]
        return {k: (str(v.get("value")), v.get("source")) for k, v in c["timed"]["start"].items()}


def _files(raw_root, files):
    """(counted paths, earlier paths, problems): each listed file's size and SHA-256 on disk, and its kind."""
    import hashlib
    counted, earlier, bad, cur = [], [], [], {}
    for rel, meta in sorted((files or {}).items()):
        p = os.path.join(raw_root, rel)
        try:
            with open(p, "rb") as f:
                b = f.read()
        except OSError:
            bad.append({"key": "file " + rel, "why": "missing"})
            continue
        if len(b) != meta.get("bytes") or hashlib.sha256(b).hexdigest() != meta.get("sha256"):
            bad.append({"key": "file " + rel, "why": "size or SHA-256 differs"})
        m = re.match(r"^([^/]+/conductor/[^/]+/r1-[^/]+)/a([0-9]+)/", rel)
        if m:
            mf = os.path.join(raw_root, m.group(1), "manifest.json")
            if mf not in cur:
                cur[mf] = _load(mf)["current"]
            if int(m.group(2)) != cur[mf]:
                earlier.append(rel)
                continue
        counted.append(rel)
    return counted, earlier, bad


def _when(live):
    ts = set()
    for L in (live or {}).values():
        if L.get("busy") or L.get("error"):
            continue
        for x in L.get("live_read_at") or []:
            if x:
                ts.add(str(x)[:10] + " " + str(x)[11:16])
    ts = sorted(ts)
    return " and ".join(ts) if len(ts) <= 2 else ts[0] + " to " + ts[-1][-5:]


def value(key, R, live, F=None):
    """The recomputed value of one manifest key, or raise KeyError for a key this check does not know."""
    p = key.split("|")
    if p[0] == "files" and F is not None:
        counted, earlier, _ = F
        return {"counted": len(counted), "earlier": len(earlier),
                "counted_bytes": sum(_FILES[k]["bytes"] for k in counted)}[p[1]]
    if key == "live|read_at":
        return _when(live)
    if key in ("sto|os_extra_min", "sto|shard_extra_min"):
        return EXTRA_LIMIT
    if key == "sto|os_extra_other_max":
        return max(s - g for x in R.values() for t in x.sto["os"]["targets"] for s, g in [x.os_seg(t)]
                   if s - g <= EXTRA_LIMIT)
    if p[0] == "live" and p[1] == "os_extra_other_max":
        out = []
        for (wl, lb), x in R.items():
            L = (live or {}).get("%s|%s" % (wl, lb)) or {}
            for t, shards in (L.get("os_shards") or {}).items():
                s, g = x.os_seg(t)
                if s - g > EXTRA_LIMIT:
                    continue
                out.append(L["os"][t]["pri_store_bytes"] - sum(z["seg_bytes"] for z in shards))
        return max(out)
    if p[0] == "live" and len(p) == 5 and p[3] in ("os_extra", "extra_shards", "uncommitted_shards"):
        L = live["%s|%s" % (p[1], p[2])]
        shards = L["os_shards"][p[4]]
        if p[3] == "os_extra":
            return L["os"][p[4]]["pri_store_bytes"] - sum(z["seg_bytes"] for z in shards)
        pick = ([z["shard"] for z in shards if z["store"] - z["seg_bytes"] > EXTRA_LIMIT] if p[3] == "extra_shards"
                else [z["shard"] for z in shards if z["segments"] and z["uncommitted"] == z["segments"]])
        pick = [str(z) for z in sorted(pick)]
        return "none" if not pick else pick[0] if len(pick) == 1 else ", ".join(pick[:-1]) + " and " + pick[-1]
    if p[0] == "live":
        if p[1] in ("chg_worst", "ratio_worst"):
            wc, wr = 0.0, 0.0
            for (wl, lb), x in R.items():
                L = (live or {}).get("%s|%s" % (wl, lb)) or {}
                if not L.get("os") or not L.get("ch") or L.get("busy"):
                    continue
                lo = sum(_os_live(v) for v in L["os"].values())
                lc = sum(v.get("bytes") or v.get("bytes_on_disk") or 0 for v in L["ch"].values())
                o, c = x.total("os"), x.total("ch")
                wc = max(wc, abs(lo - o) / o, abs(lc - c) / c)
                wr = max(wr, abs((lo / lc) / (o / c) - 1))
            return wc if p[1] == "chg_worst" else wr
        x = R[(p[1], p[2])]
        L = live["%s|%s" % (p[1], p[2])]
        lo = sum(_os_live(v) for v in L["os"].values())
        lc = sum(v.get("bytes") or v.get("bytes_on_disk") or 0 for v in L["ch"].values())
        return {"os": lo - x.total("os"), "ch": lc - x.total("ch")}[p[3]] if p[3] != "ratio" else lo / lc
    if p[0] == "price":
        x = list(R.values())[0]
        return (((x.rep.get("tests") or {}).get("cost") or {}).get("1") or {})["sut_usd_per_h"][p[1]]
    if p[0] == "settings":
        S = {k: x.settings() for k, x in R.items()}
        n = {len(v) for v in S.values()}
        keys = set().union(*[set(v) for v in S.values()])
        diff = [k for k in keys if len({S[r].get(k) for r in S}) > 1]
        return list(n)[0] if p[1] == "tracked" else list(n)[0] - len(diff)
    if p[0] == "all":
        ns = [len(x.hot[s][q]) for x in R.values() for q in x.sc for s in ("os", "ch")]
        return sum(1 for n in ns if n == max(ns)) if p[1] == "n_at_max" else len(ns)
    if p[0] == "floor":
        g = [x.cal["os"]["engine"]["p50"] - x.cal["ch"]["engine"]["p50"] for x in R.values()
             if x.cal.get("os") and x.cal.get("ch")]
        return min(g) if p[2] == "min" else max(g)
    wl, lb = p[0], p[1]
    if "~" in lb:
        a, b = lb.split("~")
        A, B = R[(wl, a)], R[(wl, b)]
        com = [q for q in A.sc if q in B.sc]
        if p[2] == "overall_ba":
            return B.overall() / A.overall()
        if p[2] == "agree":
            return sum(A.verdict.get(q) == B.verdict.get(q) for q in com)
        if p[2] == "b_in_a":
            return sum(A.ci[q][0] <= B.ratio(q) <= A.ci[q][1] for q in com)
        lr = sorted(abs(math.log(B.ratio(q) / A.ratio(q))) for q in com)
        if p[2] == "med_change":
            return math.exp(float(np.median(lr))) - 1
        if p[2] == "p90_change":
            return math.exp(lr[min(len(lr) - 1, int(math.ceil(0.9 * len(lr))) - 1)]) - 1
        s = p[2].split("_")[0]
        return math.exp(float(np.median([abs(math.log(B.med(s, q) / A.med(s, q))) for q in com]))) - 1
    if lb == "consistency":
        xs = [x for (w, _), x in R.items() if w == wl]
        allq = set().union(*[set(x.sc) for x in xs])
        inall = [q for q in allq if all(q in x.sc for x in xs)]
        if p[2] == "scored_all_runs":
            return len(inall)
        return sum(1 for q in inall if all(x.verdict.get(q) == "ch" for x in xs))
    x = R[(wl, lb)]
    k = p[2]
    if re.match(r"^(Q|W)\d+R?$", k):
        q = k
        if p[3] == "ratio":
            return x.ratio(q)
        if p[3] == "diff":
            return x.med("os", q) - x.med("ch", q)
        s = p[3]
        if p[4] == "failed":
            return len(x.fail[s].get(q) or [])
        if p[4] == "timed_total":
            n = len(x.fail[s].get(q) or []) + len(x.hot[s].get(q) or [])
            return n if x.hot[s].get(q) else len(x.fail[s].get(q) or [])
        if p[4] == "over":
            return x.over[s][q]["median_ms"]
    if k == "overall":
        return x.overall()
    if k.startswith("overall_with_"):
        return x.overall([k[len("overall_with_"):]])
    if k == "first":
        fq = [q for q in x.sc if q in x.first["os"] and q in x.first["ch"]]
        return _gm([x.first["os"][q] / x.first["ch"][q] for q in fq])
    if k == "gm":
        return x.gm(p[3])
    if k == "gm_gap_shown":
        return float(_r1(x.gm("os")) - _r1(x.gm("ch")))
    if k == "sum":
        return sum(x.med(p[3], q) for q in x.sc)
    if k == "thr":
        return x.thr()
    if k == "count":
        return sum(1 for q in x.sc if x.verdict.get(q) == p[3])
    if k == "pct":
        pp = int(p[3][1:])
        return _gm([x.pctl("os", q, pp) / x.pctl("ch", q, pp) for q in x.sc])
    if k in ("nocache_ratio", "nocache_ch_cost"):
        qs = [q for q in x.sc if x.nc.get(q)]
        if k == "nocache_ratio":
            return _gm([x.med("os", q) / float(np.median(x.nc[q])) for q in qs])
        return _gm([float(np.median(x.nc[q])) / x.med("ch", q) for q in qs])
    if k == "floor":
        if p[3] == "engine_gap":
            return x.cal["os"]["engine"]["p50"] - x.cal["ch"]["engine"]["p50"]
        return x.cal[p[4]][p[3]]["p50"]
    if k == "ing":
        if p[3] == "ratio":
            return x.ing["ch"]["rows_per_s"] / x.ing["os"]["rows_per_s"]
        return x.ing[p[3]]["rows_per_s"]
    if k == "slice":
        v = x.settings()["search.concurrent.max_slice_count"][0]
        return int(v)
    if k == "parquet":
        return x.pq(p[3] if len(p) > 3 else None)
    if k == "rows":
        if p[3] == "both":
            return x.ing["os"]["rows"]
        return x.prows(p[3])
    if k == "os_segments":
        return x.sto["os"]["targets"][p[3]]["stats"]["segments_count"]
    if k == "sto" and p[3] in ("os_live", "os_extra", "ratio_live", "os_store", "ratio_store"):
        t, ts = p[4], list(x.sto["os"]["targets"])
        g = sum(x.os_seg(z)[1] for z in ts) if t == "both" else x.os_seg(t)[1]
        o = sum(x.os_seg(z)[0] for z in ts) if t == "both" else x.os_seg(t)[0]      # the store on disk (D-467)
        c = x.total("ch") if t == "both" else x.tbytes("ch", t)
        return {"os_live": g, "os_extra": o - g, "ratio_live": g / c, "os_store": o, "ratio_store": o / c}[p[3]]
    if k == "sto":
        m = p[3]
        t = p[4] if len(p) > 4 else None
        ts = list(x.sto["os"]["targets"])
        if t == "both" or t is None:
            o, c, n, pq = x.total("os"), x.total("ch"), x.ing["os"]["rows"], x.pq()
        else:
            o, c, n, pq = x.tbytes("os", t), x.tbytes("ch", t), x.prows(t), x.pq(t)
        if t is not None and t != "both" and len(ts) == 1 and m in ("os_src", "ch_src"):
            pq = x.pq()
        return {"os": o, "ch": c, "ratio": o / c, "os_per_row": o / n, "ch_per_row": c / n, "os_src": o / pq,
                "ch_src": c / pq}[m]
    raise KeyError(key)


NUM = re.compile(r"[\u2212+\-]?[0-9][0-9,]*(?:\.[0-9]+)?")


def shown(text, v, key):
    """The text is v rounded as shown: the first number in the text, read with its unit, equals v rounded to the
    decimals the text shows (half up). Returns None when it holds, else the expected text number."""
    m = NUM.search(text)
    if not m:
        return "no number"
    s = m.group(0).replace("\u2212", "-").replace(",", "")
    neg = s.startswith("-")
    num = Decimal(s.lstrip("+-"))
    dec = len(s.split(".")[1]) if "." in s else 0
    rest = text[m.end():]
    if text.startswith("\u00b1"):                         # a noise limit: +-x%
        want = Decimal(v * 100)
    elif rest.startswith("%"):
        want = Decimal((v - 1) * 100) if key.split("|")[-1] in (
            "overall", "first", "ratio", "p99", "nocache_ratio", "nocache_ch_cost", "overall_ba") or \
            key.split("|")[-1].startswith("overall_with_") else Decimal(v * 100)
        if key.split("|")[-1].endswith("_change") or key.startswith("live|"):
            want = Decimal(v * 100)
    elif rest.startswith(" GB"):
        want = Decimal(v) / Decimal(10 ** 9)
    elif rest.startswith(" B (") or rest.startswith(" B") and "|chg" in key:
        want = Decimal(v)
    elif rest.startswith("/h"):
        want = Decimal(v)
    else:
        want = Decimal(v)
    a = abs(want).quantize(Decimal(1).scaleb(-dec), rounding=ROUND_HALF_UP)
    if a != num:
        return "%s (%d decimals)" % (a, dec)
    if num != 0 and (want < 0) != neg and not text.startswith("\u00b1") and not key.endswith("_change") \
            and key.split("|")[-1] not in ("gm_gap_shown",):
        return "sign"
    return None


_FILES = {}


def check(numbers, raw_root, runs, live=None, files=None):
    R = {(r["wl"], r["label"]): Run(raw_root, r) for r in runs}
    diffs, n = [], 0
    F = None
    if files is not None:
        _FILES.clear()
        _FILES.update(files)
        F = _files(raw_root, files)
        diffs += F[2]
        n += len(files) - len(F[2])
    for x in numbers:
        k, v, t = x["k"], x["v"], x["text"]
        try:
            w = value(k, R, live, F)
        except KeyError:
            diffs.append({"key": k, "why": "not recomputed"})
            continue
        except Exception as ex:  # noqa: BLE001  a value that cannot be recomputed is a difference
            diffs.append({"key": k, "why": "%s: %s" % (type(ex).__name__, ex)})
            continue
        n += 1
        if isinstance(v, str) or isinstance(w, str):
            if v != w or t != w:
                diffs.append({"key": k, "page": v, "text": t, "recomputed": w})
            else:
                n += 1
            continue
        if not (w == v or abs(w - v) <= 1e-9 * max(1.0, abs(w), abs(v))):
            diffs.append({"key": k, "page": v, "recomputed": w})
            continue
        n += 1
        bad = shown(t, w, k)
        if bad:
            diffs.append({"key": k, "text": t, "expected": bad})
    return {"checked": n, "diffs": diffs, "keys": len({x["k"] for x in numbers})}
