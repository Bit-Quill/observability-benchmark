# SPDX-License-Identifier: Apache-2.0
"""D-366: the independent check of a summary page (obench.report.summary).

    python -m obench.report.summarycheck <summary.html> <merged report dir or campaign-report.json>...

A second implementation: no code shared with summary.py or obench.report.p95two. D-443: the P95 figures the page
shows (heat-map cells, overview, overall results, categories, OpenSearch-faster tables, size charts, largest gaps,
the P95 ratio column) are recomputed by obench.report.twosyscheck, the independent check of the two-system report's
P95 figures (its own type-7 P95, geometric means and bootstrap intervals over the same seeds), with the page's query
set; the formatting rules are written again here. It reads the same input files,
recomputes every number the page shows (overview rows, heat-map cells and their hover text, category cells, the
OpenSearch-faster tables, the size charts, the repeat-run figures, the load/storage/answer table, the all-numbers
rows, every derived statement, the query panels and the SHA-256 of each input) with its own code, and compares the
text in the HTML. Per query it also checks the inputs against each other: the comparison's ratio against the merged
report's medians, the report's p50/p90/p99 against its own percentiles of the recorded executions, and a panel's
texts and raw-body SHA-256 against the report's answer evidence where the report has it.

check(html, paths) -> {"checked": n, "diffs": [(what, got, want)]}; the command exits 1 on any difference.
"""
from __future__ import annotations

import hashlib
import html as H
import json
import math
import os
import re
import statistics
import sys

from . import twosyscheck as T2

V_CH, V_OS, V_ND = "lower latency: ch", "lower latency: os", "no measurable difference"


# ---------------------------------------------------------------- own statistics and formatting
def perc(xs, p):
    s = sorted(xs)
    i = (len(s) - 1) * p / 100.0
    lo = int(math.floor(i))
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (i - lo)


def geo(xs):
    xs = [x for x in xs if x and x > 0]
    return math.exp(math.fsum(math.log(x) for x in xs) / len(xs)) if xs else None


def factor(r): return r if r >= 1 else 1.0 / r


def tx(r):
    f = factor(r)
    return ("%.1f×" % f) if f >= 10 else ("%.2f×" % f)


def tms(v):
    if v is None:
        return "–"
    if v < 100:
        return "%.1f" % v
    if v < 10000:
        return "{:,.0f}".format(v)
    return "%.1f s" % (v / 1000)


def tlow(r): return "%.0f%%" % (100 * (1 - 1 / factor(r)))


def tpc(v): return "%.1f%%" % (v * 100)


def trows(n):
    if not n:
        return "–"
    return ("%.1f M" % (n / 1e6)) if n < 1e9 else ("%.2f B" % (n / 1e9))


def who(r): return "CH" if r >= 1 else "OS"


def order_key(q):
    m = re.match(r"^([A-Z]+)(\d+)$", q)
    return (m.group(1), int(m.group(2))) if m else (q, 0)


def strip(s):
    return H.unescape(re.sub(r"<[^>]+>", "", s))


TIER_ORDER = ["XS", "S", "M", "L", "XL"]


NOTE95 = ("Numbers shown are P95; which system is lower and the no-difference band are decided on medians "
          "(D-441).")


def t_dir(r, ch):
    return tx(r) if (r >= 1) == ch else ("CH " if r >= 1 else "OS ") + tx(r)


def t_os(r):
    return tx(r) if r < 1 else "CH " + tx(r)


def t_n(n):
    return " n=%d" % n if n is not None and n < 20 else ""


def f95(a, q):
    """The shown figures of one query, from twosyscheck's recomputation; the medians when it has none."""
    E, x = a["E"], a["st"][q]
    k = "t|q|%s" % q
    if (k + "|r95") in E:
        return {"r": E[k + "|r95"][0], "lo": E[k + "|r95|lo"][0], "hi": E[k + "|r95|hi"][0],
                "o": E[k + "|p95|os"][0], "c": E[k + "|p95|ch"][0], "no": E[k + "|p95|os|n"][0],
                "nc": E[k + "|p95|ch|n"][0], "p95": True}
    return {"r": x["r"], "lo": x["lo"], "hi": x["hi"], "o": x["os"].get(50), "c": x["ch"].get(50), "no": None,
            "nc": None, "p95": False}


def t_sub(y):
    ns = [n for n in (y["no"], y["nc"]) if n is not None]
    return "%s/%s%s" % (tms(y["o"]), tms(y["c"]), t_n(min(ns)) if ns else "")


def t_other(a):
    """D-459: the overall P95 ratio favours the system the median headline does not."""
    r, g = a["head"], a["ov95"]
    return bool(g) and (g[0] >= 1) != (r >= 1)


def t_head(a):
    r, g = a["head"], a["ov95"]
    if t_other(a):
        return "%s faster on medians; %s lower at P95, %s" % (who(r), who(g[0]), tx(g[0]))
    return "%s faster, %s %s" % (who(r), "P95" if g else "median", t_dir(g[0] if g else r, r >= 1))


# ---------------------------------------------------------------- inputs, read independently
def read_run(i, path):
    f = os.path.join(path, "campaign-report.json") if os.path.isdir(path) else path
    raw = open(f, "rb").read()
    d = json.loads(raw.decode("utf-8"))
    runs = d.get("runs") or [{}]
    r0 = runs[0]
    run_id = str(r0.get("run_id"))
    camp = str((r0.get("record") or {}).get("name") or os.path.basename(os.path.dirname(os.path.abspath(f))))
    ds = sorted((d.get("systems") or {}).get("datasets") or {})
    tier = "+".join(ds) or "?"
    dirn = os.path.basename(os.path.dirname(os.path.abspath(f)))
    label = (dirn[len(camp) + 1:] if dirn.startswith(camp + "-") else tier) or tier
    wl = str((d.get("workload") or {}).get("id") or "w1").upper()
    blk = (d.get("summary") or {})
    rb = (blk.get("runs") or {}).get(run_id) or {}
    cmpb = rb.get("queries") or {}
    cat = d.get("catalog") or {}
    unsc = set(cat.get("unscored") or {})
    failed = set((r0.get("excluded") or {}).get("failed") or [])
    mq = (d.get("merged") or {}).get("queries") or {}
    verdict = {q: (v.get("readings") or [None])[0] for q, v in mq.items()}
    pt = (d.get("tests") or {}).get("per_test") or {}
    ser, s2 = pt.get("TC-SER-01") or {}, pt.get("TC-SER-02") or {}
    sf2 = set()
    for x in d.get("serial_failures") or []:
        if x.get("test") == "TC-SER-02":
            sf2.add((x.get("query"), x.get("system")))
    st = {}
    for q, v in ser.items():
        if not isinstance(v, dict):
            continue
        row = {}
        for s in ("os", "ch"):
            rounds = ((v.get(s) or {}).get("rounds") or {})
            keys = sorted(rounds, key=lambda k: int(k) if str(k).isdigit() else 0)
            ms = []
            errs = 0
            for k in keys:
                ms += [float(t) for t in rounds[k].get("ms") or []]
                errs += int(rounds[k].get("errors") or 0)
            x = {"n": len(ms), "err": errs, "ms": ms}
            if ms:
                own = {p: perc(ms, p) for p in (50, 90, 95, 99)}
                if len(keys) == 1:
                    rr = rounds[keys[0]]
                    for p in (50, 90, 99):
                        x[p] = float(rr["p%d" % p])
                        x["d%d" % p] = abs(x[p] - own[p])
                    med = (mq.get(q) or {}).get(s + "_ms")
                    if med and len(runs) == 1:
                        x[50] = float(med)
                        x["dm"] = abs(x[50] - own[50])
                else:
                    for p in (50, 90, 99):
                        x[p] = own[p]
                x[95] = T2._pct95(ms)          # D-443: the exact rule of the shown P95s
                x["max"] = max(ms)
            fr = list((((s2.get(q) or {}).get(s) or {}).get("rounds") or {}).values())
            x["first"] = fr[0] if fr and fr[0] else None
            x["ffail"] = (q, s) in sf2
            row[s] = x
        c = cmpb.get(q)
        m = mq.get(q) or {}
        if c:
            row["r"], row["lo"], row["hi"], row["thr"] = c["ratio"], c.get("lo"), c.get("hi"), c.get("threshold")
            if m.get("os_ms") and m.get("ch_ms"):
                row["r_ok"] = abs(c["ratio"] - m["os_ms"] / m["ch_ms"]) <= 1e-6 * c["ratio"]
        elif m.get("os_ms") and m.get("ch_ms"):
            row["r"], row["lo"], row["hi"], row["thr"] = m["os_ms"] / m["ch_ms"], None, None, None
        st[q] = row
    scored = [q for q in (r0.get("scored_ids") or []) if q not in failed and q not in unsc and q in mq and q in st
              and st[q].get("r") is not None and st[q]["os"]["n"] and st[q]["ch"]["n"]]
    scored.sort(key=order_key)
    E = T2.expected(d, ids=scored)
    all95 = bool(scored) and all(("t|q|%s|r95" % q) in E for q in scored) and "t|ov|r95" in E
    ov95 = (E["t|ov|r95"][0], E["t|ov|r95|lo"][0], E["t|ov|r95|hi"][0]) if all95 else None
    if len(runs) == 1:
        ov = r0.get("overall") or {}
    else:
        ov = (d.get("merged") or {}).get("overall") or {}
    ing = pt.get("TC-ING-01") or {}
    sto = (((pt.get("TC-STO-01") or {}).get("summary") or {}).get("1") or {}).get("bytes") or {}
    aa = rb.get("aa_drift_p90")
    return {"key": "r%d" % i, "file": f, "sha": hashlib.sha256(raw).hexdigest(), "d": d, "run": run_id, "camp": camp,
            "tier": tier, "label": label, "wl": wl, "st": st, "sc": scored, "v": verdict, "failed": failed,
            "unsc": unsc, "head": ov.get("geomean"), "lo": ov.get("lo"), "hi": ov.get("hi"), "cat": cat,
            "rows": (((ing.get("os") or {}).get("rounds") or {}).get("1") or {}).get("rows"),
            "io": (ing.get("os") or {}).get("mean_rows_per_s"), "ic": (ing.get("ch") or {}).get("mean_rows_per_s"),
            "so": (sto.get("os_disk") or {}).get("total"), "sch": (sto.get("ch_disk") or {}).get("total"),
            # D-392, derived here on its own: a round-1 storage reading of a target that had not settled
            "sunsettled": any((v or {}).get("settled") is False for r in (((((pt.get("TC-STO-01") or {}).get(
                "summary") or {}).get("1") or {}).get("read") or {}).values()) for v in (r.get("targets") or {})
                .values()) or bool(((((pt.get("TC-STO-01") or {}).get("summary") or {}).get("1") or {})
                                     .get("errors"))),          # D-398: a failed storage reading too
            "spq": (sto.get("parquet") or {}).get("total"),
            "gates": ((d.get("tests") or {}).get("gates") or {}).get("counts") or {},
            "val1": (pt.get("TC-VAL-01") or {}).get("1") or {}, "aa": aa,
            "thr": (max([0.05] + list(aa.values())) if aa else None),
            "sec": (((((d.get("readings") or {}).get("headline") or {}).get("rounds") or {}).get(run_id) or {})
                    .get("second") or {}).get("overall"),
            "cats": (d.get("merged") or {}).get("categories") or {}, "sfail": d.get("serial_failures") or [],
            "ex": blk.get("examples") or {}, "reasons": r0.get("exclusion_reasons") or {},
            "plan": r0.get("plan") or {}, "code": str((r0.get("record") or {}).get("code_hash") or "")[:12],
            "general": _general(d, run_id), "path": f, "E": E, "ov95": ov95}


def _general(d, run_id) -> bool:
    """D-417, derived here on its own: the run's OpenSearch domain ran the general engine (its hardware record's
    engine mode, or the domain config's, is GENERAL); runs on another engine are never repeat runs of each other."""
    o = ((((d.get("systems") or {}).get("hardware") or {}).get(run_id) or {}).get("os") or {})
    m = o.get("engine_mode") or (o.get("domain_config") or {}).get("engine_mode")
    return str(m or "").strip().upper() == "GENERAL"


def derived(a):
    st, sc = a["st"], a["sc"]
    a["pp"] = {}
    for p in (90, 95, 99):
        a["pp"][p] = geo([st[q]["os"][p] / st[q]["ch"][p] for q in sc]) if sc else None
    fq = [q for q in sc if st[q]["os"]["first"] and st[q]["ch"]["first"]]
    a["first"] = geo([st[q]["os"]["first"] / st[q]["ch"]["first"] for q in fq])
    a["cnt"] = {k: [q for q in sc if a["v"].get(q) == v] for k, v in (("c", V_CH), ("n", V_ND), ("o", V_OS))}
    return a


# ---------------------------------------------------------------- the check
class Checker:
    def __init__(self, page, paths):
        self.page = page
        self.bad, self.ok = [], 0
        self.runs = [derived(read_run(i, p)) for i, p in enumerate(paths)]
        self.K = {a["key"]: a for a in self.runs}

    def eq(self, what, got, want):
        if got == want:
            self.ok += 1
        else:
            self.bad.append((what, got, want))

    def name(self, a):
        multi = len({x["camp"] for x in self.runs}) > 1
        return "%s %s" % (a["wl"], a["label"]) + (" (%s)" % a["camp"] if multi else "")

    def side_txt(self, x, r):
        if not x:
            return "–"
        return tx(x) if (x >= 1) == (r >= 1) else ("OS " if x < 1 else "CH ") + tx(x)

    def run(self):
        p = self.page
        for a in self.runs:
            for q, x in a["st"].items():
                if "r_ok" in x:
                    self.eq("ratio = os/ch median %s %s" % (a["key"], q), x["r_ok"], True)
                for s in ("os", "ch"):
                    if "dm" in x[s]:
                        self.eq("median vs executions %s %s %s" % (a["key"], q, s), x[s]["dm"] <= 0.0051, True)
                    for k in (50, 90, 99):
                        if ("d%d" % k) in x[s]:
                            self.eq("p%d vs executions %s %s %s" % (k, a["key"], q, s), x[s]["d%d" % k] <= 0.0051, True)
            if a["head"] and a["sc"] and len(a["d"].get("runs") or []) == 1:
                self.eq("headline = geomean of ratios %s" % a["key"],
                        abs(geo([a["st"][q]["r"] for q in a["sc"]]) / a["head"] - 1) < 1e-6, True)
        self.eq("D-441 note", p.count(NOTE95), 1)
        self.overview(p)
        self.cells(p)
        self.cats(p)
        self.osm(p)
        self.other(p)
        self.rows(p)
        self.claims(p)
        self.panels(p)
        self.inputs(p)
        self.minis(p)
        self.scatter(p)
        return {"checked": self.ok + len(self.bad), "diffs": self.bad}

    def overview(self, p):
        seen = set()
        for m in re.finditer(r'<div class="ovr" data-k="ov\|(\w+)">(.*?)</div></div></div>', p, re.S):
            k = m.group(1)
            a = self.K[k]
            seen.add(k)
            body = H.unescape(re.sub(r"<[^>]+>", "|", m.group(2)))
            r = a["head"]
            g = a["ov95"]
            v, lo, hi = g if g else (r, a["lo"], a["hi"])
            self.eq("ov text %s" % k, ("|%s|" % t_head(a)) in body, True)
            self.eq("ov lower %s" % k, ("%s%s lower latency at %s" % ((who(v) + " ") if t_other(a) else "", tlow(v),
                                                                       "P95" if g else "the median")) in body, True)
            ci = "[%.2f, %.2f]" % (lo, hi) if lo is not None else "interval not recorded"
            self.eq("ov ci %s" % k, ci in body, True)
            self.eq("ov median %s" % k, ("median %s" % self.side_txt(r, r)) in body, True)
            for q_ in (90, 99):
                self.eq("ov p%d %s" % (q_, k), ("p%d %s" % (q_, self.side_txt(a["pp"][q_], r))) in body, True)
            self.eq("ov first %s" % k, ("first %s" % self.side_txt(a["first"], r)) in body, True)
            self.eq("ov rows %s" % k, ("%s rows · %d queries" % (trows(a["rows"]), len(a["sc"]))) in body, True)
            segs = re.findall(r'<div class="([cno])" style="width:[\d.]+%">(\d*)</div>', m.group(2))
            self.eq("ov counts %s" % k, {c: int(n or 0) for c, n in segs},
                    {c: len(v) for c, v in a["cnt"].items() if v})
            if a["cnt"]["o"]:
                self.eq("ov os list %s" % k, ("OS faster:| " + ", ".join(a["cnt"]["o"])) in body, True)
        self.eq("ov rows present", sorted(seen), sorted(a["key"] for a in self.runs if a["head"]))

    def cells(self, p):
        n = 0
        for m in re.finditer(r'<td class="c( ns| nd)?" data-k="cell\|(\w+)\|(\w+)"(?: data-verdict="(\w+)")?[^>]*>'
                             r'<b>([^<]*)</b><span>([^<]*)</span></td>', p):
            cls, k, q, ver, big, sub = m.groups()
            a = self.K[k]
            x = a["st"][q]
            n += 1
            o50, c50 = x["os"][50], x["ch"][50]
            y = f95(a, q)
            if q in a["sc"]:
                v = a["v"].get(q)
                if v == V_ND:
                    self.eq("cell nd %s %s" % (k, q), (cls, H.unescape(big)), (" nd", "≈%s%.2f" % ("OS " if y["r"] < 1 else "", factor(y["r"]))))
                else:
                    self.eq("cell %s %s" % (k, q), (cls, ver, H.unescape(big)),
                            (None, "os" if v == V_OS else "ch",
                             (("OS " + t_os(y["r"])) if y["r"] < 1 else t_os(y["r"])) if v == V_OS else t_dir(y["r"], True)))
                self.eq("cell ms %s %s" % (k, q), H.unescape(sub), t_sub(y))
            else:
                lab = "fail" if q in a["failed"] else ("ref" if q in a["unsc"] else "n/s")
                self.eq("cell ns %s %s" % (k, q), (cls, H.unescape(big), H.unescape(sub)),
                        (" ns", tx(y["r"]), "%s · %s" % (lab, t_sub(y))))
        want = sum(1 for a in self.runs for q, x in a["st"].items() if x.get("r") is not None and x["os"]["n"]
                   and x["ch"]["n"] and q in self.titles_of(a["wl"]))
        self.eq("cell count", n, want)
        for m in re.finditer(r'data-k="cell\|(\w+)\|(\w+)"[^>]*title="([^"]*)"', p):
            k, q, t = m.group(1), m.group(2), H.unescape(m.group(3))
            x = self.K[k]["st"][q]
            o, c = x["os"], x["ch"]
            faster = "ClickHouse" if o[50] > c[50] else "OpenSearch"
            ci = "[%.3f, %.3f]" % (x["lo"], x["hi"]) if x["lo"] is not None else "not recorded"
            thr = "%.0f%%" % (x["thr"] * 100) if x["thr"] is not None else "not recorded"
            y = f95(self.K[k], q)
            p95 = (" P95 OS %s / CH %s ms, P95 ratio %.3f [%.3f, %.3f]; max OS %s / CH %s ms." % (
                tms(y["o"]), tms(y["c"]), y["r"], y["lo"], y["hi"], tms(o["max"]), tms(c["max"]))
                if y["p95"] else " No execution lists recorded: the cell shows the median.")
            self.eq("tip %s %s" % (k, q), all(s in t for s in (
                "OpenSearch %s ms, ClickHouse %s ms (p50 of %d and %d runs)" % (tms(o[50]), tms(c[50]), o["n"], c["n"]),
                "%s faster by %s ms (%.0f%% lower latency)" % (faster, tms(abs(o[50] - c[50])),
                                                               100 * (1 - min(o[50], c[50]) / max(o[50], c[50]))),
                "Ratio %.3f, 95%% interval %s, noise limit %s" % (x["r"], ci, thr),
                "p90 OS %s / CH %s ms; p99 OS %s / CH %s ms." % (tms(o[90]), tms(c[90]), tms(o[99]), tms(c[99])) + p95)),
                True)

    def titles_of(self, wl):
        best = {}
        for a in self.runs:
            if a["wl"] == wl and len(a["cat"].get("titles") or {}) > len(best):
                best = a["cat"].get("titles") or {}
        return best

    def cats(self, p):
        for m in re.finditer(r'data-k="cat\|(\w+)\|(\w+)"[^>]*><b>([^<]*)</b><span>n (\d+)</span>', p):
            k, c, big, n = m.groups()
            a = self.K[k]
            qs = [q for q in a["sc"] if c in ((a["cat"].get("categories") or {}).get(q) or [])]
            ys = [f95(a, q) for q in qs]
            g = geo([y["r"] for y in ys]) if qs and all(y["p95"] for y in ys) else geo([a["st"][q]["r"] for q in qs])
            self.eq("cat %s %s" % (k, c), (H.unescape(big), int(n)), (("OS " if g < 1 else "") + tx(g), len(qs)))

    def osm(self, p):
        per = {}
        for m in re.finditer(r'<tr data-k="osm\|(\w+)\|(\w+)">(.*?)</tr>', p, re.S):
            k, q = m.group(1), m.group(2)
            a = self.K[k]
            x = a["st"][q]
            per[k] = per.get(k, 0) + 1
            cells = [strip(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", m.group(3), re.S)]
            y = f95(a, q)
            self.eq("osm %s %s" % (k, q), cells[2:], [tms(y["o"]) + t_n(y["no"]), tms(y["c"]) + t_n(y["nc"]),
                                                      tms(y["c"] - y["o"]),
                                                      ("%s (%s lower)" % (tx(y["r"]), tlow(y["r"]))) if y["r"] < 1
                                                      else "not at P95 (CH %s)" % tx(y["r"])])
            self.eq("osm verdict %s %s" % (k, q), a["v"].get(q), V_OS)
        for k, n in per.items():
            self.eq("osm rows %s" % k, n, len(self.K[k]["cnt"]["o"]))

    def other(self, p):
        for m in re.finditer(r'<tr data-k="oth\|(\w+)">(.*?)</tr>', p, re.S):
            k = m.group(1)
            a = self.K[k]
            c = [strip(x) for x in re.findall(r"<td[^>]*>(.*?)</td>", m.group(2), re.S)]
            v1 = a["val1"].get("counts") or {}
            g = a["gates"]
            want = [self.name(a), trows(a["rows"]), "{:,.0f}".format(a["io"]) if a["io"] else "–",
                    "{:,.0f}".format(a["ic"]) if a["ic"] else "–",
                    "%.1f×" % (a["ic"] / a["io"]) if a["io"] and a["ic"] else "–",
                    "%.1f" % (a["so"] / 1e9) if a["so"] else "–", "%.1f" % (a["sch"] / 1e9) if a["sch"] else "–",
                    ("%.2f×" % (a["so"] / a["sch"]) + (" (pending)" if a["sunsettled"] else ""))
                    if a["so"] and a["sch"] else "–",
                    "%.1f" % (a["spq"] / 1e9) if a["spq"] else "–",
                    "%.0f" % (a["so"] / a["rows"]) if a["so"] and a["rows"] else "–",
                    "%d/%d" % (g.get("done", 0), sum(g.values()))]
            got = [c[0], c[1], c[2], c[3], c[4], c[6], c[7], c[8], c[9], c[10], c[13]]
            self.eq("oth %s" % k, got, want)
            self.eq("oth val %s" % k, c[11].startswith("= %d · ≈ %d · ≠ %d" % (
                v1.get("match", 0), v1.get("approx", 0), v1.get("mismatch", 0))), True)

    def rows(self, p):
        n = 0
        for m in re.finditer(r'<tr data-k="row\|(\w+)\|(\w+)">(.*?)</tr>', p, re.S):
            k, q = m.group(1), m.group(2)
            a = self.K[k]
            x = a["st"][q]
            o, c = x["os"], x["ch"]
            n += 1
            cells = [strip(t) for t in re.findall(r"<td[^>]*>(.*?)</td>", m.group(3), re.S)]
            ci = "[%.3f, %.3f]" % (x["lo"], x["hi"]) if x["lo"] is not None else "not recorded"
            want = [q, tms(o[50]), tms(o[90]), tms(o[95]), tms(o[99]),
                    "%d%s" % (o["n"], (" (+%d failed)" % o["err"]) if o["err"] else ""),
                    tms(c[50]), tms(c[90]), tms(c[95]), tms(c[99]),
                    "%d%s" % (c["n"], (" (+%d failed)" % c["err"]) if c["err"] else ""), "%.3f" % x["r"], ci]
            self.eq("row %s %s" % (k, q), cells[:13], want)
            if q in a["sc"]:
                self.eq("row verdict %s %s" % (k, q), cells[13], {V_CH: "ClickHouse", V_OS: "OpenSearch",
                                                                  V_ND: "≈ none"}.get(a["v"].get(q), "–"))
            self.eq("row diff %s %s" % (k, q), cells[14:16], [tms(abs(o[50] - c[50])), "%.0f%%" % (
                100 * (1 - min(o[50], c[50]) / max(o[50], c[50])))])

            def fr(s):
                return tms(s["first"]) if s["first"] else ("failed" if s["ffail"] else "–")
            self.eq("row first %s %s" % (k, q), cells[16], "%s / %s" % (fr(o), fr(c)))
            y = f95(a, q)
            self.eq("row p95 ratio %s %s" % (k, q), cells[17], ("%.3f" % y["r"]) if y["p95"] else "–")
        self.eq("row count", n, sum(1 for a in self.runs for x in a["st"].values() if x.get("r") is not None and
                                    x["os"]["n"] and x["ch"]["n"]))

    # ------------------------------------------------------------ derived statements
    def pairs(self):
        g = {}
        for a in self.sorted_runs():
            if a["plan"].get("name") and a["plan"].get("hash") and a["code"]:
                g.setdefault((a["wl"], a["tier"], a["plan"]["name"], a["plan"]["hash"], a["code"], a["general"]),
                             []).append(a)
        return g

    def abst(self, a, b):
        X, Y = a["st"], b["st"]
        com = sorted(set(a["sc"]) & set(b["sc"]), key=order_key)

        def chg(f):
            v = []
            for q in com:
                fa, fb = f(X[q]), f(Y[q])
                if fa and fb:
                    v.append(abs(math.log(fb / fa)))
            v.sort()
            if not v:
                return None, None
            return math.exp(statistics.median(v)) - 1, math.exp(v[int(0.9 * (len(v) - 1) + 0.5)]) - 1

        def fr(x):
            return x["os"]["first"] / x["ch"]["first"] if x["os"]["first"] and x["ch"]["first"] else None
        return dict(n=len(com), head=abs(b["head"] / a["head"] - 1), r=chg(lambda x: x["r"]),
                    o=chg(lambda x: x["os"][50]), c=chg(lambda x: x["ch"][50]), f=chg(fr),
                    agree=sum(1 for q in com if a["v"].get(q) == b["v"].get(q)),
                    inside=sum(1 for q in com if X[q]["lo"] is not None and X[q]["lo"] <= Y[q]["r"] <= X[q]["hi"]))

    def claims(self, p):
        for m in re.finditer(r'<span data-k="claim\|([^"]*)">([^<]*)</span>', p):
            parts = m.group(1).split("|")
            kind, args = parts[0], parts[1:]
            got = H.unescape(m.group(2))
            self.eq("claim %s" % m.group(1), got, self.claim_value(kind, args))

    def claim_value(self, kind, args):
        R = self.runs
        if kind == "head":
            return t_head(self.K[args[0]])
        if kind == "oslist":
            q = self.K[args[0]]["cnt"]["o"]
            return ", ".join(q) if q else "none"
        if kind == "oslistx":
            a = self.K[args[0]]
            return ", ".join("%s (%s)" % (q, t_os(f95(a, q)["r"])) for q in sorted(a["cnt"]["o"],
                                                                                  key=lambda q: a["st"][q]["r"]))
        if kind == "osn":
            return "%d" % len(self.K[args[0]]["cnt"]["o"])
        if kind in ("sto_lo", "sto_hi"):
            v = [a["so"] / a["sch"] for a in R if a["so"] and a["sch"] and not a["sunsettled"]]
            return "%.2f×" % (min(v) if kind == "sto_lo" else max(v))
        if kind in ("ing_lo", "ing_hi"):
            v = [a["ic"] / a["io"] for a in R if a["io"] and a["ic"]]
            return "%.1f×" % (min(v) if kind == "ing_lo" else max(v))
        if kind == "gates":
            g = self.K[args[0]]["gates"]
            return "%d of %d" % (g.get("done", 0), sum(g.values()))
        if kind == "sfail":
            q = sorted({x["query"] for x in self.K[args[0]]["sfail"]}, key=order_key)
            return ", ".join(q) if q else "none"
        if kind == "top":
            a = self.K[args[0]]
            top = sorted(a["cnt"]["c"], key=lambda q: -f95(a, q)["r"])[:5]
            return "; ".join("%s %s vs %s ms (%s)" % (q, tms(f95(a, q)["o"]), tms(f95(a, q)["c"]),
                                                      t_dir(f95(a, q)["r"], True)) for q in top)
        if kind == "nexec":
            return "{:,}".format(sum(x[s]["n"] for a in R for x in a["st"].values() for s in ("os", "ch")))
        if kind == "tail":
            t = []
            for a in R:
                if a["wl"] == args[0] and a["head"]:
                    vals = [abs(a["pp"][q] / a["head"] - 1) for q in (90, 95, 99) if a["pp"][q]]
                    if vals:
                        t.append(max(vals))
            return tpc(max(t))
        if kind == "sec_gap":
            return tpc(max(abs(a["sec"] / a["head"] - 1) for a in R if a["sec"] and a["head"]))
        if kind in ("ab_head", "ab_p90", "st_head", "st_med", "st_p90", "st_agree", "st_in", "st_os", "st_ch",
                    "st_first"):
            a, b = self.K[args[0]], self.K[args[1]]
            grp = [g for g in self.pairs().values() if a in g and b in g and len(g) > 1]
            if not grp or grp[0][0] is not a:
                return "(not a repeat pair)"
            x = self.abst(a, b)
            return {"ab_head": lambda: tpc(x["head"]), "st_head": lambda: tpc(x["head"]),
                    "ab_p90": lambda: "%.0f%%" % (x["r"][1] * 100), "st_med": lambda: tpc(x["r"][0]),
                    "st_p90": lambda: tpc(x["r"][1]), "st_agree": lambda: "%d" % x["agree"],
                    "st_in": lambda: "%d" % x["inside"], "st_os": lambda: tpc(x["o"][0]), "st_ch": lambda: tpc(x["c"][0]),
                    "st_first": lambda: tpc(x["f"][1])}[kind]()
        return "(unknown claim kind %s)" % kind

    # ------------------------------------------------------------ panels
    def panels(self, p):
        allq = set()
        for wl in {a["wl"] for a in self.runs}:
            allq |= set(self.titles_of(wl))
        secs = re.findall(r'<section class="qx" id="qx-(\w+)"', p)
        self.eq("one panel per query", sorted(secs, key=order_key), sorted(allq, key=order_key))
        links = set(re.findall(r'<a class="ql" href="#qx-(\w+)"', p))
        self.eq("every link has a panel", sorted(links - set(secs)), [])
        ev = {}
        for m in re.finditer(r'data-k="qxt\|(\w+)\|(\w+)\|(os|ch)">(.*?)</(pre|p)>', p, re.S):
            k, q, s, body, tag = m.groups()
            ex = self.K[k]["ex"].get(q) or {}
            want = ((ex.get("texts") or {}).get(s))
            self.eq("panel text %s %s %s" % (k, q, s), H.unescape(body) if tag == "pre" else None,
                    want if want else None)
            if want:
                evs = ev.setdefault(k, self.evidence(self.K[k]))
                if q in evs:
                    self.eq("panel text = report evidence %s %s %s" % (k, q, s), want, evs[q]["texts"].get(s))
        for m in re.finditer(r'data-k="qxb\|(\w+)\|(\w+)\|(os|ch)">(.*?)</(pre|p)>', p, re.S):
            k, q, s, body, tag = m.groups()
            r = ((self.K[k]["ex"].get(q) or {}).get("raw") or {}).get(s)
            if tag == "pre":
                self.eq("raw preview %s %s %s" % (k, q, s), H.unescape(body), (r or {}).get("preview", "")[:4000])
            evs = ev.setdefault(k, self.evidence(self.K[k]))
            if r and q in evs and (evs[q].get("raw") or {}).get(s):
                self.eq("raw sha = report evidence %s %s %s" % (k, q, s), r.get("sha256"), evs[q]["raw"][s].get("sha256"))
            if r and r.get("preview") is not None and not r.get("truncated") and len(r["preview"].encode()) == r.get("bytes"):
                self.eq("raw body intact %s %s %s" % (k, q, s), hashlib.sha256(r["preview"].encode()).hexdigest(),
                        r.get("sha256"))
        for m in re.finditer(r'data-k="qxr\|(\w+)\|(\w+)">(.*?)</p>', p, re.S):
            k, q = m.group(1), m.group(2)
            line = H.unescape(m.group(3))
            sd = (self.K[k]["ex"].get(q) or {}).get("sides") or {}
            for nm, s in (("OpenSearch", "os"), ("ClickHouse", "ch")):
                x = sd.get(s) or {}
                n = x.get("n_rows")
                want = "%s: %s, HTTP %s, %s, %s bytes, %s ms." % (
                    nm, x.get("status"), x.get("http_status"),
                    ("%d row%s" % (n, "" if n == 1 else "s")) if n is not None else "rows not recorded",
                    "{:,}".format(x["n_bytes"]) if x.get("n_bytes") is not None else "–", tms(x.get("latency_ms")))
                self.eq("panel response %s %s %s" % (k, q, s), want in line, True)

    def evidence(self, a):
        """{qid: set} of TC-VAL-01 round 1 literal set 0 from the report's evidence files beside it, if any."""
        out = {}
        d = os.path.dirname(a["path"])
        for f in sorted(os.listdir(d)) if os.path.isdir(d) else []:
            if not (f.startswith("evidence-") and f.endswith(".json") and a["run"] in f):
                continue
            try:
                doc = json.load(open(os.path.join(d, f)))
            except (OSError, ValueError):
                continue
            for s in doc.get("sets") or []:
                if s.get("test") == "TC-VAL-01" and s.get("literal_set") == 0 and s.get("round") == 1 \
                        and s["qid"] not in out and (s.get("texts") or {}).get("source") == "stored":
                    out[s["qid"]] = s
        return out

    def inputs(self, p):
        got = {m.group(1): m.group(2) for m in re.finditer(r'data-k="input\|(\w+)">.*?SHA-256 <code>([0-9a-f]{64})</code>',
                                                           p)}
        self.eq("inputs", got, {a["key"]: a["sha"] for a in self.runs})

    def minis(self, p):
        for m in re.finditer(r'<div class="card" data-k="mini\|(\w+)\|(\w+)">(.*?)</div>', p, re.S):
            k, q = m.group(1), m.group(2)
            big = self.K[k]
            tiers, seen = [], set()
            for a in self.sorted_runs():
                if a["wl"] == big["wl"] and a["tier"] not in seen:
                    seen.add(a["tier"])
                    tiers.append(a)
            vals = re.findall(r'font-weight="600">([^<]*)</text>', m.group(3))
            want = [tms(f95(a, q)["o"]) for a in tiers] + [tms(f95(a, q)["c"]) for a in tiers]
            self.eq("mini %s %s" % (k, q), [H.unescape(v) for v in vals], want)
            r = big["st"][q]["r"]
            self.eq("mini head %s %s" % (k, q), ("%s faster, P95 %s" % (who(r), t_dir(f95(big, q)["r"], r >= 1)))
                    in strip(m.group(3)), True)

    def sorted_runs(self):
        def tr(t):
            return TIER_ORDER.index(t) if t in TIER_ORDER else len(TIER_ORDER)
        return sorted(self.runs, key=lambda a: (a["wl"], tr(a["tier"]), a["tier"], a["label"], a["key"]))

    def scatter(self, p):
        for m in re.finditer(r'<div class="card sq" data-k="ab\|(\w+)\|(\w+)">(.*?)</div>', p, re.S):
            a, b = self.K[m.group(1)], self.K[m.group(2)]
            pts = re.findall(r"<title>(\w+): A ([\d.]+), B ([\d.]+)", m.group(3))
            com = sorted(set(a["sc"]) & set(b["sc"]), key=order_key)
            self.eq("scatter %s %s" % (a["key"], b["key"]), [(q, x, y) for q, x, y in pts],
                    [(q, "%.2f" % a["st"][q]["r"], "%.2f" % b["st"][q]["r"]) for q in com])


def check(page: str, paths: list) -> dict:
    return Checker(page, paths).run()


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) < 2:
        sys.exit(__doc__)
    page = open(argv[0], encoding="utf-8").read()
    res = check(page, argv[1:])
    print("checked %d values, %d differ" % (res["checked"], len(res["diffs"])))
    for d in res["diffs"][:60]:
        print("  DIFF", d)
    return 1 if res["diffs"] else 0


if __name__ == "__main__":
    sys.exit(main())
