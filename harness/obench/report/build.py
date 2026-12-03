# SPDX-License-Identifier: Apache-2.0
"""Final report from a run directory: one self-contained HTML file (report/index.html) plus summary.md and
report.json. Sections: summary, serial latency per query with drill-in panels, first-run and
cold, sweeps, dashboards, alerts, ingest and storage, freshness and queries under ingest, time-range and volume
scaling, isolation, soak, limits, capability table, answer gate, validity gates, reruns, environment and cost,
"How this was measured" per test, and Appendix A. Every number comes from the run's raw files."""
from __future__ import annotations

import json
import math
import os
import statistics
from html import escape

from .. import gates as gates_mod
from .. import rules, serialfail, stats
from . import categories as CATS
from . import chlayout, textcheck
from ..rundir import read_json, write_json
from .html import CSS, NAME, SYS, bar_chart, fmt, hbars, line_chart, ratio_chart, status_span, strip, table
from .model import RunModel

# A p99 over fewer samples than this is close to the largest sample (of 20 samples it is interpolated between the two
# largest), so it is labelled with its n and "~max", as on Mission Control.
SMALL_N = 100


def p99_label(samples) -> str:
    v = fmt(stats.pct(samples, 99))
    return v if len(samples) >= SMALL_N or v in ("-", "n/a") else "%s (n=%d, ~max)" % (v, len(samples))

D77_TEXT = ("Every throughput test (SAT-PROBE, TC-CON-01..05, TC-PEAK-01) ramps until each system saturates (D-77): "
            "after the planned steps, while the highest step is not saturated, a step at 1.5 x its rate is added with "
            "the same warm-up and measure window. Saturated means the SLO or the error limit is broken, under 90% of the "
            "offered rate is achieved, every in-flight slot is taken (backpressure), the OS-OPT search thread pool "
            "rejects or queues 100 or more, or the busiest node reaches 90% CPU. The knee is the best step meeting the "
            "SLO below the step that saturated, confirmed with the knee repeats. Driver processes are added at about "
            "one per 150 req/s over both clients. A unit FAILS when the client becomes the limit first (scheduling lag "
            "p99 >= 5 ms with slots free, or client CPU >= 70%), when the ramp reaches its cap (12 extra steps, 90 "
            "minutes, or the rate the driver processes can offer), or when the verdict is anything but saturated. "
            "TC-HOLD-01 holds at a knee and fails when that knee failed; a hold whose source sweep has no knee is not "
            "applicable and does not fail the unit (D-90). A failed unit keeps its measurements and is "
            "listed with its reason; it is not scored.")
D79_TEXT = ("Knee search (D-79). A sweep (TC-CON-01..05) climbs its planned steps (percent of the capacity estimate "
            "from the serial medians) and stops after 2 saturated steps in a row. When the lowest planned step is "
            "already saturated, it steps down instead, halving the rate until a step meets every limit; it fails "
            "after 6 steps down or below 1 req/s. When no planned step saturates, the D-77 ramp continues. It then "
            "bisects between the last good step and the first saturated step until they are within 10% (at most 3 "
            "steps), and confirms the knee with the knee repeats. TC-HOLD-01 holds at that knee. TC-PEAK-01 starts "
            "at the sweep's first saturated step and reads OK answers only. OpenSearch requests are signed (SigV4) "
            "just before they are sent, after they get an in-flight slot, so a request that waited longer than the "
            "signature's 5-minute validity is not rejected as expired; the wait still counts in the latency.")
D80_TEXT = ("Knee target of the M-Q sweep (D-80). TC-CON-04 on the M-Q mix searches its knee at p99 <= 5 s for both "
            "systems, and TC-HOLD-01 holds at that knee against the same 5 s target; TC-PEAK-01 starts at the sweep's "
            "first saturated step. The mix's own 2 s target is kept as a secondary reading: the highest step that met "
            "it, over this sweep's steps and the earlier attempts of the same unit, which is not a scored knee. Why: "
            "the single-query latency of the slowest M-Q queries approaches 2 s, so a p99 of 2 s on a mix that "
            "includes them cannot be met at any rate, and a sweep against it measures single-query latency, not "
            "throughput; 5 s lies above their single-query latency with margin, so the knee reflects load. This "
            "target was decided after round 1 had been observed; every round and both systems were then run on the "
            "same code with the 5 s target, and the earlier 2 s attempts are kept, labelled superseded. Every other "
            "test, SAT-PROBE included, keeps its own target.")


def ramp_rows(tid, sy, part, v) -> list:
    """Drill-in rows of one sweep part: the extra steps of the D-77 ramp and the step that saturated."""
    rp = v.get("ramp") or {}
    sat = v.get("saturation") or {}
    extra = ", ".join("%s %s req/s" % (x["step"], fmt(x.get("offered_rps"))) for x in rp.get("extra_steps") or [])
    at = rp.get("saturated_at") or sat.get("step_above") or ((v.get("reading") or {}).get("saturating_step"))
    d77 = "FAIL" if not sat.get("saturated") and tid != "TC-PEAK-01" else ("FAIL" if tid == "TC-PEAK-01" and
                                                                          rp.get("stop") != "saturated" else "pass")
    return [tid, NAME.get(sy, sy), escape(part or "-"), escape(extra or "none"), escape(str(rp.get("stop") or "")),
            escape(str(at or "-")), escape(",".join(rp.get("reasons") or []) or str(sat.get("stop_reason") or "")),
            escape(sat.get("label") or ""), status_span("pass" if d77 == "pass" else "fail")]


G06_TEXT = ("G-06 (client not saturated) checks every open-loop step up to the reading: the lag p99 of the requests "
            "(send time minus scheduled time) must stay under the lateness limit and the client CPU p95 under 70%. "
            "Steps above the reading only warn. Backpressure rule (D-76): when every in-flight slot of a step was "
            "taken, requests waited for a free slot because the system answered slowly; that wait is the system "
            "pushing back, not the client falling behind. On such a step G-06 judges the driver's own scheduling lag "
            "(timer wake-up minus scheduled time) and the client CPU, and the slot wait (p50/p95/p99, share of "
            "requests that waited, the cap) is kept as saturation evidence: `backpressure` is a system-limit reason "
            "in the saturation verdict. The latency of every step is still measured from the scheduled time, so the "
            "slot wait stays in the reported p99. G-06 still fails when the driver's own lag or the client CPU is "
            "over its limit, cap full or not.")


CONN_TEXT = ("Each driver process keeps one pooled connection per in-flight slot and node, so a request opens a new "
             "connection (TCP connect and TLS handshake) only while the pool is warming up or after the server "
             "closed an idle connection. Per step: the measured requests (warm-up excluded) that opened a connection "
             "and the connect time of those requests; the connect time is part of their latency. TC-CAL-01 measures "
             "the handshake cost per system (no-op on a new connection).")


def rate_text(rate) -> str:
    """A sweep's max rate at its target, as shown. The driver records 0.0 when no step met the target."""
    if rate is None:
        return "n/a"
    return fmt(rate) if rate > 0 else "no step met"


def bp_note(sat: dict | None) -> str:
    """The D-76 note of a saturation record: where the in-flight cap was full."""
    b = (sat or {}).get("backpressure")
    if not b:
        return ""
    return "cap full: system backpressure at %s (cap %s, slot wait p99 %s ms, %s%% waited, client lag p99 %s ms)" % (
        b.get("step"), b.get("inflight_cap"), fmt(b.get("slot_wait_p99_ms")), fmt(b.get("slot_waited_pct"), 1),
        fmt(b.get("lag_p99_ms"), 2))


METHOD = {
    "qualify": "Host and network qualification hook run on the ClickHouse hosts and clients; pass/fail with the "
               "evidence file.",
    "compat": "Before measurements: versions (G-01), GA-only ClickHouse settings (G-11), OS-OPT T0 settings read back "
              "(G-14), AWS template re-test (G-15, reported only), cold mechanism (G-16); "
              "every catalog text parsed by its engine (OS _explain, CH EXPLAIN).",
    "calibrate": "No-op round trips (OS signed GET /, CH SELECT 1) and a cross-check of driver timing against an "
                 "independent HTTP client on the same connection settings.",
    "floor": "Unscored. Sequential requests on the kept connection: the front-end no-op (OS GET /, CH SELECT 1), the "
             "query-engine no-op (OS SQL SELECT 1, CH SELECT 1) and Q0 (100 timestamps of a 10-hour window), on one "
             "fixed window and on windows of their own; per kind p50/p90/p99, the differences between kinds, and an "
             "answer check of every pull.",
    "ingest": "The same canonical Parquet files loaded in time order into new index/table names for this round; "
              "rows/s over the scored targets; afterwards count and content checksums compared with the dataset "
              "manifest (G-03).",
    "storage": "After settle: engine-reported bytes per target, bytes per row and the ratio to the canonical Parquet.",
    "validate": "Every query with several literal sets on both engines, compared by its equivalence rule; "
                "percentiles and distinct counts against the exact ClickHouse reference of the same load; result "
                "sizes checked against the OS-OPT row cap (G-13); generator invariants (G-17).",
    "serial": "Per query: warm-up executions recorded (not scored), then hot iterations with rotated literals and "
              "window offsets until the iteration cap or the time box; query order shuffled per round with a seed. "
              "Latency is the client round trip (monotonic clock, full body read).",
    "aa": "The serial procedure twice back to back on the same load; per-query drift between the passes, whose p90 "
          "enters the tie rule.",
    "first_run": "After each fresh load and the answer gate: one execution per query with a literal set reserved "
                 "for first-run; no cache-clear command on either side.",
    "cold": "Per query: every data node rebooted and checked (uptimes restart, cluster green), a no-op round trip, "
            "one execution with a literal set reserved for cold, then post-cold executions (informational).",
    "sweep": "Open-loop Poisson arrivals at steps relative to a serial-derived capacity estimate; warm-up then "
             "measured period per step; the best step meeting the SLO repeated; latency measured from the scheduled "
             "send time, so client queueing is not hidden. The scheduler never sleeps longer than 50 ms in one wait.",
    "under_ingest": "Steady ingest at a fraction of the lower of the two ingest rates (same absolute rate on both) "
                    "while the mix runs at a fraction of the lower of the two knees.",
    "freshness": "One marker row per second during steady ingest; each marker polled until visible; lag from "
                 "marker write to first visible poll.",
    "dashboard": "Virtual users refresh their dashboard on a fixed schedule with seeded offsets; all panels of a "
                 "refresh are sent at once; completion time is the end of the last panel.",
    "alerts": "Each rule is evaluated once per period at its own phase over the window ending at that time; an "
              "evaluation not finished within its period counts as missed.",
    "window": "Each query at several window lengths with rotated offsets; a cell whose answer reaches the result "
              "cap is skipped; latency ratio to the shortest window.",
    "isolation": "The SRE mix at a fixed open-loop rate alone and next to closed-loop heavy streams; p99 relative to "
                 "the run alone.",
    "soak": "A fixed open-loop rate for a long period; p99 per window and its trend.",
    "limits": "Heavy probes at growing windows with a timeout; outcome per probe is listed, not timed.",
    "scaling": "Another tier loaded under its own names and the serial test run on it; per-query latency ratio to "
               "the headline tier.",
    "capability": "Query forms one engine cannot parse or answer, feature probes, and queries excluded by the "
                  "answer gate; listed, not timed.",
    "saturation_probe": "One light query per engine, open-loop, the rate doubled every short step (several driver "
                        "processes on both clients as the rate needs) until the system, not the client, stops it.",
    "sweep_ingest": "M-MIX read sweep under steady rate-limited ingest into scratch targets at fixed shares of the "
                    "lower TC-ING-01 rate; a step counts only with ingest within 5% of its target and no failed or "
                    "rejected write.",
    "hold": "The knee of each source sweep held open-loop in fixed windows; 10% lower and held again, at most twice, "
            "when a window misses the p99 target or the error limit.",
    "peak": "Each source sweep continued above 150% of its capacity estimate in +25% steps until the achieved rate "
            "falls under 90% of the offered rate twice, errors pass 1%, p99 passes 10x the target, or 4 steps ran.",
}


def _med(v):
    v = [x for x in v if x is not None]
    return statistics.median(v) if v else None


def _boot():
    return int(os.environ.get("OBENCH_BOOT", "10000"))



SERFAIL_HEAD = ["query", "system", "unit", "failed / total", "kind", "HTTP", "engine's reason as the client recorded it",
                "over-limit probe (TC-SER-06)"]


def kinds_text(kinds: dict) -> str:
    from ..serialfail import KINDS
    return "; ".join("%s: %d" % (KINDS.get(k, "not attributable to the engine"), n) for k, n in sorted(kinds.items()))


def after_hot_note(ah) -> str:
    """The note under a first-run figure that a `campaign rerun` measured after the hot pass ({(round, system)})."""
    if not ah:
        return ""
    return ('<p class="note"><b>%s</b>: %s. TC-SER-02 was rerun (<code>campaign rerun</code>) after TC-SER-01 on the '
            'same load, so each query still ran once on a literal set not used before, but on a load that had served '
            'the hot pass; these are not first runs after a fresh load.</p>' % (
                escape(serialfail.AFTER_HOT[0].upper() + serialfail.AFTER_HOT[1:]),
                escape(", ".join("%s round %d" % (NAME[s], r) for r, s in sorted(ah)))))


def sensitivity_label(ov, headline, used: dict) -> str:
    """The sensitivity reading in words: the figure, the headline beside it, and which value each added query used."""
    if not ov:
        return "no figure: no query left out for failed executions was compared on both systems"
    parts = []
    for q, u in used.items():
        parts.append("%s (%s)" % (q, "; ".join(u) if u else "no failed timed TC-SER-01 execution: its samples as timed"))
    return ("%.2f [%.2f, %.2f] over %d queries, against the headline %s: every query left out for failed executions "
            "added back, each failed TC-SER-01 execution counted at the value named: %s" % (
                ov["geomean"], ov["lo"], ov["hi"], ov["n"],
                ("%.2f over %d" % (headline["geomean"], headline["n"])) if headline else "n/a", ", ".join(parts)))


QUICK_STAMP = ('<p class="note" style="font-weight:bold;border:2px solid #b00;padding:6px">QUICK MODE: functional '
               'check, not for comparison</p>')

class Report:
    def __init__(self, m: RunModel):
        self.m = m
        self.cat = m.cat
        self.sections = []
        self.panels = []
        self.summary_lines = []
        self.data = {}

    def add(self, anchor, title, body):
        self.sections.append((anchor, title, body))

    # ------------------------------------------------------------------ serial
    def serial(self):
        m = self.m
        rounds = m.rounds("TC-SER-01")
        hot = {}       # qid -> sys -> {round: hot samples}
        warm = {}
        for r in rounds:
            for s in SYS:
                res = m.scored_result("TC-SER-01", s, r) or {}
                for q, v in (res.get("queries") or {}).items():
                    if v.get("hot"):
                        hot.setdefault(q, {}).setdefault(s, {})[r] = v["hot"]
                    if r == rounds[0] and v.get("warmup"):
                        warm.setdefault(q, {})[s] = v["warmup"]
        scored, gate_state = self._scored(rounds)
        excluded = {}
        if scored is not None:
            # from the validation summaries, not from the hot samples: a query that failed on a system has none
            _, empty, validated, changed = self._gate_sets(rounds)

            def in_order(qs):   # as `ids` below: catalog order, then queries outside the catalog
                return [q for q in self.cat.ids() if q in qs] + sorted(q for q in qs if q not in self.cat.queries)
            # D-147: a query whose text changed since the round ran is listed apart, with the reason
            excluded = {"answers": in_order(validated - scored - empty - set(changed)), "empty": in_order(empty)}
            if changed:
                excluded["changed"] = in_order(changed)
            self.data["changed_reasons"] = changed
        # D-184: a query with an engine-side failed execution in a serial latency unit (TC-SER-01, TC-SER-02, TC-SER-04)
        # that ended done is left out of every score of the run, like a query the answer gate excluded
        from .. import serialfail
        sfail = serialfail.excluded(serialfail.run_failures(m))
        if sfail:
            order = [q for q in self.cat.ids() if q in sfail] + sorted(q for q in sfail if q not in self.cat.queries)
            excluded["failed"] = order
            # the sensitivity reading adds back only what D-184 left out: not a query another gate excluded too
            self._sf_eligible = set(sfail) if scored is None else set(sfail) & set(scored)
            if scored is not None:
                scored = scored - set(sfail)
            self.data["serial_failures"] = {q: sfail[q] for q in order}
            gate_state = (gate_state + " " if gate_state else "") + _failed_note(
                order, None if scored is None else self._sf_eligible, excluded.get("changed") or (),
                excluded.get("empty") or ())
        aa = 0.0
        for s in SYS:
            res = m.scored_result("TC-AA-01", s, 1) or {}
            aa = max(aa, float(res.get("drift_p90") or 0.0))
        cmp_ = {}
        # D-180: unscored queries take the bootstrap seeds after every scored one, so their presence moves no CI
        order = [q for q in hot if not self.cat.unscored(q)] + [q for q in hot if self.cat.unscored(q)]
        for i, (q, d) in enumerate((q, hot[q]) for q in order):
            if all(d.get(s) for s in SYS):
                cmp_[q] = stats.compare_query(list(d["os"].values()), list(d["ch"].values()), B=_boot(), seed=i,
                                              aa_p90=aa)
        ids = [q for q in self.cat.ids() if q in hot] + [q for q in hot if q not in self.cat.queries]
        med = {q: {s: _med([x for samples in hot[q].get(s, {}).values() for x in samples]) for s in SYS}
               for q in ids}
        # D-180: an unscored catalog query is timed and listed, never part of a score
        unscored = {q: self.cat.unscored(q) for q in ids if self.cat.unscored(q)}
        sc_ids = [q for q in ids if q in cmp_ and (scored is None or q in scored) and q not in unscored
                  and q not in sfail]
        cats = {k: v for k, v in ((k, stats.suite_score(cmp_, self.cat.in_category(sc_ids, k)))
                                  for k in self.cat.category_keys()) if v}
        overall = stats.suite_score(cmp_, sc_ids)
        self.data.update(cmp=cmp_, hot=hot, med=med, categories=cats, overall=overall, scored=scored, aa=aa,
                         warm=warm, ids=ids, excluded=excluded)
        if unscored:
            self.data["unscored"] = unscored
        if sfail:
            self.data["sensitivity"] = self._sensitivity(hot, cmp_, sc_ids, sfail, rounds, aa, overall)
        rows = []
        prev = chlayout.previous(m.lock)
        for q in ids:
            e = cmp_.get(q)
            qq = self.cat.queries.get(q)
            lab = chlayout.label(q) if prev else None
            rows.append(['<a href="#q-%s">%s</a>' % (q, q), escape(qq.title if qq else q) + (
                ' <span class="note">(%s)</span>' % escape(", ".join(CATS.short(k) for k in self.cat.categories_of(q)))
                if self.cat.categories_of(q) else "") + (
                ' <span class="note">(CH: %s)</span>' % escape(lab) if lab else ""), fmt(med[q]["os"]),
                         fmt(med[q]["ch"]), "%.2f [%.2f, %.2f]" % (e["ratio"], e["lo"], e["hi"]) if e else "n/a",
                         "no tie-rule reading (unscored)" if e and q in unscored else
                         escape(self._reading(e)) if e else "n/a",
                         ('<span title="%s">unscored</span>' % escape(unscored[q])) if q in unscored else
                         "scored" if (scored is None or q in scored) and q not in sfail else status_span("excluded")])
        def cat_rows(ks):
            return [[escape(self.cat.category_label(k)), "%.2f [%.2f, %.2f]" % (cats[k]["geomean"], cats[k]["lo"],
                                                                              cats[k]["hi"]), cats[k]["n"]]
                    for k in ks if k in cats]
        lv_rows = cat_rows([k for k in self.cat.category_keys() if k.startswith("lvl")])
        uc_rows = cat_rows([k for k in self.cat.category_keys() if not k.startswith("lvl")])
        if overall:
            lv_rows.append(["all", "%.2f [%.2f, %.2f]" % (overall["geomean"], overall["lo"], overall["hi"]), overall["n"]])
        # D-258: the scored count, the headline's queries (the kept ones less the failed and the unscored ones)
        nsc = (" Scored: %d %s." % (len(sc_ids), "query" if len(sc_ids) == 1 else "queries")
               if scored is not None and (sfail or unscored) else "")
        note = ('<p class="note">%s%s%s Click a query id for its texts, rule, answer gate and per-round numbers. '
                '<span class="sw os"></span>OS-OPT <span class="sw ch"></span>CH, pooled hot median over %d round(s), '
                'log scale. Ratio below 1: OS-OPT lower latency. Tie threshold max(5%%, 2 x round spread, A/A p90 '
                '%.1f%%).</p>' % (gate_state, (" Unscored (timed and listed, in no score, D-180): %s." % "; ".join(
                    "%s, %s" % (q, unscored[q]) for q in unscored)) if unscored else "", nsc, len(rounds), 100 * aa))
        self.add("queries", "Serial latency per query (TC-SER-01, hot)",
                 note + (self._serfail_html(sfail) if sfail else "")
                 + "<h3>Category scores (geomean of OS-OPT/CH ratios, 95% CI)</h3>"
                 + '<p class="note">%s</p>' % CATS.NOTE
                 + "<h4>By level</h4>" + table(["level", "ratio [CI]", "queries"], lv_rows)
                 + "<h4>By use case</h4>" + table(["use case", "ratio [CI]", "queries"], uc_rows) + bar_chart(ids, med)
                 + "<h3>Ratio OS-OPT / CH with 95% CI</h3>" + ratio_chart(ids, cmp_)
                 + "<h3>Table</h3>" + table(["id", "query", "OS-OPT ms", "CH ms", "ratio [CI]", "reading", "gate"], rows))
        if aa or m.rounds("TC-AA-01"):
            dr = []
            for s in SYS:
                res = m.scored_result("TC-AA-01", s, 1) or {}
                for q, d in sorted((res.get("drift") or {}).items()):
                    dr.append([NAME[s], q, "%.2f%%" % (100 * d)])
            self.add("aa", "A/A noise floor (TC-AA-01)", '<p class="note">p90 drift %.2f%% enters the tie rule.</p>'
                     % (100 * aa) + table(["system", "query", "drift"], dr))

    def _sensitivity(self, hot, cmp_, sc_ids, sfail, rounds, aa, overall) -> dict:
        """D-184 sensitivity reading: the headline with every query left out for failed executions added back, each
        failed TC-SER-01 execution counted at the unit's time limit, or at the median the over-limit probe (TC-SER-06,
        D-185) measured for that query, round and system (a probe median over its own limit counts at that limit, a
        lower bound). A query that failed only in TC-SER-02 or TC-SER-04 enters with its TC-SER-01 samples as timed."""
        from .. import serialfail
        probe = serialfail.probe_results_with_post(self.m)   # the post-plan's probe too
        pad, used = {}, {}
        for q, ents in sfail.items():
            for e in ents:
                if e["test"] != "TC-SER-01":
                    continue
                s = "os" if e["system"] == "os" else "ch"
                v, lab = serialfail.probe_value_ms(probe, e["round"], e["system"], q)
                if v is None:
                    v, lab = float(e["limit_s"]) * 1000.0, "the %g s limit" % float(e["limit_s"])
                pad.setdefault(q, {}).setdefault(s, {})[e["round"]] = (int(e["failed"]), v)
                used.setdefault(q, []).append("%s round %s: %d of %d at %s" % (NAME[s], e["round"], e["failed"],
                                                                              e["total"], lab))
        cmp_s, order = {}, [q for q in self.cat.ids() if q in sfail] + sorted(q for q in sfail if q not in self.cat.queries)
        elig = getattr(self, "_sf_eligible", set(sfail))
        for i, q in enumerate(order):
            if self.cat.unscored(q) or q not in elig:
                continue
            d = {}
            for s in SYS:
                for r in rounds:
                    base = list(((hot.get(q) or {}).get(s) or {}).get(r) or [])
                    n, v = ((pad.get(q) or {}).get(s) or {}).get(r) or (0, None)
                    if base or n:
                        d.setdefault(s, {})[r] = base + [v] * n
            if all(d.get(s) for s in SYS):
                # seeds after every query of the headline, so the reading moves none of its intervals
                cmp_s[q] = stats.compare_query(list(d["os"].values()), list(d["ch"].values()), B=_boot(),
                                               seed=len(cmp_) + i, aa_p90=aa)
        ids = list(sc_ids) + [q for q in order if q in cmp_s]
        ov = stats.suite_score({**cmp_, **cmp_s}, ids)
        return {"overall": ov, "headline": overall, "added": [q for q in order if q in cmp_s],
                "not_compared": [q for q in order if q not in cmp_s and q in elig and not self.cat.unscored(q)],
                "other_gate": [q for q in order if q not in elig],
                "per_query": {q: cmp_s[q]["ratio"] for q in cmp_s},
                "values": {q: used.get(q) or ["no failed timed TC-SER-01 execution: its TC-SER-01 samples as timed"]
                           for q in order if q in cmp_s},
                "label": sensitivity_label(ov, overall, {q: used.get(q) for q in order if q in cmp_s})}

    def _serfail_html(self, sfail) -> str:
        """D-184: the queries left out of scoring for failed executions, per unit: failed/total, kind, HTTP status
        and the engine's reason as the client recorded it; the over-limit probe's reading beside it (D-185); the
        sensitivity reading."""
        from .. import serialfail
        probe = serialfail.probe_results_with_post(self.m)   # the post-plan's probe too
        rows = []
        for q, ents in sfail.items():
            for e in ents:
                pr = probe.get((e["round"], e["system"]))
                pv = ("none timed out" if pr == "none" else
                      (pr.get(q) or {}).get("label") or "not probed" if isinstance(pr, dict) else "probe not run")
                rows.append([q, NAME["os" if e["system"] == "os" else "ch"], escape("%s round %s" % (e["test"], e["round"])),
                             "%d / %d" % (e["failed"], e["total"]), escape(kinds_text(e["kinds"])),
                             escape(", ".join(str(h) for h in e["http"]) or "none"),
                             "<code>%s</code>" % escape(" | ".join(e["reasons"])), escape(pv)])
        sens = self.data.get("sensitivity") or {}
        return ('<h3 id="serial-failures">Queries left out of scoring for failed executions (D-184)</h3>'
                '<p class="note">An execution that failed on the engine\'s side (no answer within the time limit, a '
                'refusal, an engine error) is a result: the query is listed here and left out of every score of this '
                'run. The over-limit probe (TC-SER-06, D-185, unscored) times each query that timed out again with a '
                '300 s limit.</p>' + table(SERFAIL_HEAD, rows)
                + ('<p class="note"><b>Sensitivity reading</b> (not the headline): %s</p>' % escape(sens["label"])
                   if sens.get("label") else ""))

    def _reading(self, e):
        if not e:
            return ""
        return e["reading"].replace(": os", ": " + NAME["os"]).replace(": ch", ": " + NAME["ch"])

    def _gate_sets(self, rounds):
        """(scored, G-20 failures, every validated query, {changed query: reason}), or None when TC-VAL-01 did not
        run. Scored: passed the answer gate in every round, not failed G-20, and ran the catalog's current text
        (D-147: obench.report.textcheck); the G-20 failures are those that passed the answer gate."""
        rounds = rounds or [1]
        vals = [v for v in (self.m.validation(r) for r in rounds) if v]
        if not vals:
            return None
        sc = None
        for v in vals:
            s = {q for q, p in (v.get("summary") or {}).items() if p.get("scored")}
            sc = s if sc is None else sc & s
        empty = set().union(*(self.m.g20_failed(r) for r in rounds)) & sc   # D-98: G-20 in TC-VAL-02
        validated = set().union(*((v.get("summary") or {}).keys() for v in vals))
        changed = {}
        cat = getattr(self, "cat", None)
        if cat is None:
            from .. import catalog
            cat = catalog.default()
        from ..oslayout import of as layout_of
        try:
            lay = layout_of(getattr(self.m, "env", None) or {})
        except ValueError:
            lay = None
        for v in vals:
            for q, why in textcheck.changed(cat, v, lay).items():       # D-315: the run's layout form
                changed.setdefault(q, why)
        # D-250: rounds of this run that ran different forms of a text are not pooled
        # D-293, D-346: likewise the ClickHouse texts those revisions changed (textcheck.entry_forms)
        forms = [{e.get("qid"): textcheck.entry_forms(e) for e in v.get("entries") or [] if textcheck.entry_forms(e)}
                 for v in vals]
        for q, why in textcheck.mixed(forms).items():
            changed.setdefault(q, why)
        return sc - empty - set(changed), empty - set(changed), validated, changed

    def _scored(self, rounds):
        sets = self._gate_sets(rounds)
        if sets is None:
            return None, "The answer gate (TC-VAL-01) did not run in this run: every query is shown and scored provisionally."
        sc, empty, _, changed = sets
        # D-258: the answer gate's count is "kept" (D-245); the scored count, less the failed and the unscored
        # queries, follows in serial()
        note = "Kept: queries that passed the answer gate in every round (%d)." % len(sc)
        if empty:
            note += (" Not scored because their answers were empty on both systems in too many parameter sets "
                     "(G-20, TC-VAL-02): %s." % ", ".join(sorted(empty)))
        if changed:
            note += (" Not scored because the catalog text changed since the round ran, so the round measured another "
                     "text (D-147): %s." % "; ".join("%s: %s" % (q, changed[q]) for q in sorted(changed)))
        return sc, note

    # ------------------------------------------------------------------ first-run, cold
    def after_hot_pass(self) -> set:
        """{(round, "os" | "ch")} whose TC-SER-02 figure was measured after the hot pass on the same load (a
        `campaign rerun`, obench.serialfail.after_hot_pass), the ClickHouse side under this comparison's schema."""
        from .model import ch_system
        cs = ch_system()
        return {(r, "os" if s == "os" else "ch") for r, s in serialfail.after_hot_pass(self.m.path)
                if s == "os" or s == cs}

    def first_cold(self):
        m = self.m
        fr = {}        # qid -> sys -> {round: ms}
        for r in m.rounds("TC-SER-02"):
            for s in SYS:
                for q, v in ((m.result("TC-SER-02", s, r) or {}).get("queries") or {}).items():
                    fr.setdefault(q, {}).setdefault(s, {})[r] = v.get("ms")
        self.data["first"] = fr
        ah = self.after_hot_pass()
        if ah:
            self.data["first_after_hot_pass"] = sorted("r%d-%s" % k for k in ah)
        if fr:
            rows = [[q, fmt(_med(list(fr[q].get("os", {}).values()))), fmt(_med(list(fr[q].get("ch", {}).values()))),
                     len(fr[q].get("os", {}))] for q in self.cat.ids() if q in fr]
            self.add("first", "First-run latency (TC-SER-02)%s" % (", " + serialfail.AFTER_HOT if ah else ""),
                     '<p class="note">One execution per query and round with a '
                     'reserved literal set after each fresh load; median over rounds; not part of the category scores.</p>'
                     + after_hot_note(ah) + table(["id", "OS-OPT ms", "CH ms", "rounds"], rows))
        cold, reasons = {}, []
        for r in m.rounds("TC-SER-03"):
            for s in SYS:
                res = m.result("TC-SER-03", s, r) or {}
                if res.get("status") == "skipped":
                    reasons.append("%s round %d: %s" % (NAME[s], r, res.get("reason")))
                for q, v in (res.get("queries") or {}).items():
                    cold.setdefault(q, {}).setdefault(s, []).append(v)
        self.data["cold"] = cold
        if cold or reasons:
            rows = []
            for q, d in cold.items():
                rows.append([q] + [fmt(_med([x.get("ms") for x in d.get(s, [])])) for s in SYS]
                            + [fmt(_med([y for x in d.get(s, []) for y in (x.get("post_cold") or [])])) for s in SYS])
            self.add("cold", "Cold latency (TC-SER-03)", ('<p class="note">%s</p>' % escape("; ".join(reasons)) if reasons else "")
                     + table(["id", "OS-OPT cold ms", "CH cold ms", "OS-OPT post-cold", "CH post-cold"], rows))

    # ------------------------------------------------------------------ open loop
    def sweeps(self):
        m = self.m
        html_, kpis, texts = "", {}, {}
        for tid in [t for t in m.tests() if t.startswith("TC-CON") and t != "TC-CON-05"]:
            for r in m.rounds(tid):
                series, read, slo = {}, {}, None
                for s in SYS:
                    res = m.result(tid, s, r)
                    if not res:
                        continue
                    slo = res.get("slo_p99_ms")
                    series[s] = [(x["achieved_rps"], x["p99_ms"]) for x in res.get("steps", []) if not x.get("repeat")
                                 and not x.get("superseded")]
                    rate = (res.get("reading") or {}).get("max_rate_at_slo")
                    scored = m.scored_result(tid, s, r) is not None
                    read[s] = rate_text(rate) + ("" if scored else " (not scored)")
                    is_knee = rate is not None and rate > 0
                    kpis.setdefault(tid, {})[s] = rate if scored and is_knee else None
                    texts.setdefault(tid, {})[s] = read[s]
                mix = (m.test_params(tid) or {}).get("mix", "")
                labs = {}
                for s in SYS:
                    rec = (m.result(tid, s, r) or {}).get("saturation") or {}
                    labs[s] = escape("; ".join(x for x in (rec.get("label") or "", bp_note(rec)) if x))
                sec = {s: (m.result(tid, s, r) or {}).get("secondary") for s in SYS}
                sec_html = ('<br/>secondary, p99 <= %s ms (D-80, not scored): OS-OPT %s; CH %s' % (
                    fmt(next(v["target_p99_ms"] for v in sec.values() if v), 0),
                    escape((sec.get("os") or {}).get("label") or "n/a"),
                    escape((sec.get("ch") or {}).get("label") or "n/a"))) if any(sec.values()) else ""
                html_ += ('<div class="kpi"><b>%s %s</b> round %d (%s p99 %s ms)<br/>%s<div class="l">max rate at the '
                          'target (req/s): OS-OPT %s, CH %s<br/>OS-OPT %s; CH %s%s</div></div>' % (
                              tid, mix, r, "knee target (D-80)" if any(sec.values()) else "SLO", fmt(slo, 0),
                              line_chart(series, slo, "achieved rate (req/s, log)"),
                              read.get("os", "n/a"), read.get("ch", "n/a"), labs["os"] or "n/a", labs["ch"] or "n/a",
                              sec_html))
        self.data["sweeps"] = kpis
        self.data["sweep_texts"] = texts
        if html_:
            self.add("sweeps", "Rate sweeps (TC-CON-01..04)", '<div class="kpis">%s</div>' % html_)

    def dash_alerts(self):
        m = self.m
        for tid, key, unit, label in (("TC-DSH-01", "users", "max_users_at_target", "users"),
                                      ("TC-ALR-01", "rules", "max_rules_at_target", "rules")):
            if tid not in m.tests():
                continue
            body = ""
            for r in m.rounds(tid):
                series, rows = {}, []
                for s in SYS:
                    res = m.result(tid, s, r) or {}
                    series[s] = [(x[key], x["p99_ms"]) for x in res.get("steps", [])]
                    for x in res.get("steps", []):
                        rows.append([NAME[s], x[key], fmt(x.get("p50_ms")), fmt(x.get("p99_ms")),
                                     x.get("missed", x.get("failed", 0)), status_span("pass" if x["meets_target"] else "fail")])
                    self.data.setdefault(tid, {})[s] = res.get(unit)
                body += "<h3>Round %d</h3>%s%s" % (r, line_chart(series, 2000, label), table(
                    ["system", label, "p50 ms", "p99 ms", "missed/failed", "target"], rows))
            self.add(tid.lower(), "%s (%s)" % (m.test_title(tid), tid), '<p class="note">Max %s at target: OS-OPT %s, '
                     'CH %s.</p>' % (label, fmt((self.data.get(tid) or {}).get("os")), fmt((self.data.get(tid) or {}).get("ch"))) + body)

    def ingest_same(self):
        """TC-ING-02 (D-119, not scored): the same NDJSON documents on both systems, beside the round's TC-ING-01."""
        m = self.m
        rows, steps = [], []
        for r in m.rounds("TC-ING-02"):
            res = m.result("TC-ING-02", "ch", r)
            if not res:
                continue
            cmp_ = res.get("comparison") or {}
            for x in cmp_.get("rows") or []:
                rows.append([r, NAME[x["system"]], escape(x["format"]), x["test"], fmt(x.get("rows_per_s")),
                             fmt(x.get("usd_per_1b_rows"), 2)])
            rows.append([r, "ratios", "CH NDJSON / CH Parquet %s; OS-OPT / CH NDJSON %s" % (
                fmt(cmp_.get("ch_ndjson_over_ch_parquet"), 2), fmt(cmp_.get("os_over_ch_ndjson"), 2)), "", "", ""])
            for t, v in (res.get("targets") or {}).items():
                steps.append([r, t, v.get("rows"), fmt(v.get("rows_per_s")), fmt(v.get("doc_bytes", 0) / 1e6 /
                              v["seconds"] if v.get("seconds") else None), v.get("errors"),
                              status_span("pass" if (res.get("identity") or {}).get(t) else "fail")])
        if rows:
            self.add("ingest-same", "Same-format bulk ingest (TC-ING-02, not scored)",
                     '<p class="note">CH loads the NDJSON documents OS-OPT receives in TC-ING-01, one JSONEachRow '
                     'insert per <code>_bulk</code> body at OS-OPT\'s loader setting, into a scratch database that '
                     'is checked (G-03) and dropped (D-119).</p>'
                     + table(["round", "system", "format", "test", "rows/s", "$ per 1B rows"], rows)
                     + table(["round", "target", "rows", "rows/s", "document MB/s", "errors", "G-03"], steps))

    def ingest_storage(self):
        m = self.m
        rows, bars, scored_rates = [], [], {s: [] for s in SYS}
        for r in m.rounds("TC-ING-01"):
            for s in SYS:
                res = m.result("TC-ING-01", s, r)
                if not res:
                    continue
                bars.append(("%s round %d" % (NAME[s], r), s, res.get("rows_per_s")))
                if m.scored_result("TC-ING-01", s, r):
                    scored_rates[s].append(res.get("rows_per_s"))
                for t, v in (res.get("targets") or {}).items():
                    rows.append([NAME[s], r, t, v.get("rows"), fmt(v.get("rows_per_s")), fmt(v.get("mb_per_s")),
                                 fmt(v.get("time_to_queryable_s")), fmt(v.get("time_to_settled_s")), v.get("errors"),
                                 v.get("rejected"), status_span("pass" if (res.get("identity") or {}).get(t) else "fail")])
        self.data["ingest"] = scored_rates
        st_rows, st_units = [], []
        for r in m.rounds("TC-STO-01"):
            for s in SYS:
                res = m.result("TC-STO-01", s, r) or {}
                if res.get("checks") is not None:      # the TC-STO-01 record of obench.loaders.sizes
                    st_units.append({"system": s, "round": r, "result": res, "status": res.get("status")})
                for t, v in (res.get("targets") or {}).items():
                    if s == "os":           # D-467: an OS-OPT size is its live segments, not the record's store
                        from ..loaders.sizes import os_counted
                        v = os_counted(v)
                    st_rows.append([NAME[s], r, t, v.get("bytes"), fmt(v.get("bytes_per_row")),
                                    fmt(v.get("ratio_vs_parquet"), 2), fmt(v.get("ratio_vs_raw_json"), 2)])
        if rows or st_rows:
            lab = ('<p class="note">CH ingest and storage: %s.</p>' % escape(chlayout.load_label())
                   if chlayout.previous(m.lock) else "")
            self.add("ingest", "Ingest (TC-ING-01) and storage (TC-STO-01)", lab + hbars(bars, "rows/s")
                     + table(["system", "round", "target", "rows", "rows/s", "MB/s", "queryable s", "settled s",
                              "errors", "429", "G-03"], rows)
                     + "<h3>Storage</h3>" + self._storage(st_units, st_rows))

    def _storage(self, st_units, st_rows) -> str:
        """TC-STO-01: the storage table of report.storage for a record with its cross-checks; an earlier record
        keeps its own table."""
        if st_units:
            from . import storage as sto
            sm = sto.summarize(st_units)
            self.data["storage"] = sm
            return sto.html(sm, table)
        return table(["system", "round", "target", "bytes", "bytes/row", "vs Parquet", "vs OTLP JSON"], st_rows)

    def fresh_mix(self):
        m = self.m
        rows = []
        for r in sorted(set(m.rounds("TC-FRS-01")) | set(m.rounds("TC-MIX-01"))):
            for s in SYS:
                f = m.result("TC-FRS-01", s, r) or {}
                x = m.result("TC-MIX-01", s, r) or {}
                lag = f.get("lag_s") or {}
                st = x.get("step") or {}
                ref = x.get("reference_step") or {}
                rows.append([NAME[s], r, fmt(lag.get("p50")), fmt(lag.get("p99")), f.get("lost"), fmt(x.get("rate_rps")),
                             fmt(st.get("p99_ms")), fmt(ref.get("p99_ms")), fmt(x.get("ingest_rows_s"))])
        if rows:
            self.add("fresh", "Freshness and queries under ingest (TC-FRS-01, TC-MIX-01)", table(
                ["system", "round", "lag p50 s", "lag p99 s", "markers lost", "M-SRE rate", "p99 under ingest ms",
                 "p99 without ingest ms", "ingest rows/s"], rows))

    def window_iso_soak_lim_scl(self):
        m = self.m
        rows = []
        for r in m.rounds("TC-WIN-01"):
            for s in SYS:
                for q, cells in ((m.result("TC-WIN-01", s, r) or {}).get("queries") or {}).items():
                    for w, c in cells.items():
                        rows.append([NAME[s], r, q, w, fmt((c.get("summary") or {}).get("median")),
                                     fmt(c.get("ratio_to_first"), 2), escape(c.get("skipped") or "")])
        if rows:
            self.add("window", "Time-range scaling (TC-WIN-01)", table(["system", "round", "query", "window", "median ms",
                                                                         "ratio to shortest", "skipped"], rows))
        rows = []
        for r in m.rounds("TC-ISO-01"):
            for s in SYS:
                for c in (m.result("TC-ISO-01", s, r) or {}).get("cases", []):
                    rows.append([NAME[s], r, c["streams"], fmt(c.get("p99_ms")), fmt(c.get("p99_vs_alone"), 2),
                                 c.get("heavy_completed"), c.get("heavy_errors"), fmt(c.get("error_rate"), 4)])
        if rows:
            self.add("iso", "Heavy-query isolation (TC-ISO-01)", table(
                ["system", "round", "heavy streams", "M-SRE p99 ms", "vs alone", "heavy done", "heavy errors",
                 "error rate"], rows))
        body = ""
        for r in m.rounds("TC-SOAK-01"):
            series, trend = {}, []
            for s in SYS:
                res = m.result("TC-SOAK-01", s, r) or {}
                series[s] = [(w["window"] + 1, w["p99_ms"]) for w in res.get("windows", [])]
                trend.append([NAME[s], fmt(res.get("rate_rps")), fmt(res.get("p99_trend_ms_per_window"), 2), res.get("errors")])
            body += line_chart(series, None, "window", "ms", logx_=False) + table(
                ["system", "rate req/s", "p99 trend ms/window", "errors"], trend)
        if body:
            self.add("soak", "Soak (TC-SOAK-01)", body)
        rows = []
        for r in m.rounds("TC-LIM-01"):
            for s in SYS:
                for p in (m.result("TC-LIM-01", s, r) or {}).get("probes", []):
                    rows.append([NAME[s], r, p["qid"], p["window"], escape(p["outcome"]), p.get("n_rows"),
                                 escape((p.get("error") or "")[:120])])
        if rows:
            self.add("limits", "Limits (TC-LIM-01)", '<p class="note">Listed, not timed.</p>' + table(
                ["system", "round", "probe", "window", "outcome", "rows", "error"], rows))
        rows = []
        for tid in ("TC-SCL-01", "TC-SCL-02"):
            for r in m.rounds(tid):
                for s in SYS:
                    res = m.result(tid, s, r) or {}
                    for q, v in (res.get("queries") or {}).items():
                        sm = (v.get("summary") or {}).get("median")
                        hm = ((self.data.get("med") or {}).get(q) or {}).get(s)
                        rows.append([tid, NAME[s], res.get("tier"), q, fmt(sm), fmt(hm),
                                     fmt(hm / sm, 2) if hm and sm else "n/a"])
        if rows:
            self.add("scaling", "Volume scaling (TC-SCL-01/02)", '<p class="note">Ratio: headline-tier hot median / '
                     'small-tier hot median per query and system.</p>' + table(
                         ["test", "system", "tier", "query", "small tier ms", "headline ms", "ratio"], rows))

    # ------------------------------------------------------------------ answers, capability, gates, reruns
    def answers(self):
        m = self.m
        rows, used = [], {}
        worst = {"os": 0.0, "ch": 0.0}
        for r in m.rounds("TC-VAL-01"):
            v = m.validation(r) or {}
            for q, p in sorted((v.get("summary") or {}).items()):
                rows.append([r, '<a href="#q-%s">%s</a>' % (q, q), status_span(p["outcome"]), p["sets"],
                             status_span(p["g13"]), escape("; ".join(p.get("reasons", [])[:2]))])
                for s in SYS:
                    worst[s] = max(worst[s], (p.get("worst_rel_err") or {}).get(s, 0.0))
            for e in v.get("entries", []):
                for x in e.get("rules") or []:
                    used[x] = used.get(x, 0) + 1
            inv = (v.get("invariants") or {}).get("status")
            if inv:
                rows.append([r, "invariants I-1..I-6 (G-17)", status_span(inv), "", "", ""])
        if rows:
            self.add("answers", "Answer gate (TC-VAL-01, G-02, G-13, G-17)", '<p class="note">Worst relative error of '
                     'an approximate metric against the exact reference: OS-OPT %.2f%%, CH %.2f%%.</p>' % (
                         100 * worst["os"], 100 * worst["ch"])
                     + table(["rule", "checks"], [[k, v] for k, v in sorted(used.items())])
                     + table(["round", "query", "outcome", "literal sets", "G-13", "reason"], rows))
        ev = getattr(self, "ev", None)
        if ev:
            from . import evidence
            from .. import catalog
            self.add("answer-evidence", "Answer validation per query (D-121)", evidence.table_html(
                evidence.per_query(ev), evidence.agreement(ev), escape, evidence.explanations(ev, catalog.default())))
        elif getattr(self, "ev_error", None):
            self.add("answer-evidence", "Answer validation per query (D-121)", '<p class="note">Not built: %s</p>'
                     % escape(self.ev_error))
        cap = []
        for r in m.rounds("TC-CAP-01"):
            for x in (m.result("TC-CAP-01", "both", r) or {}).get("rows", []):
                cap.append([escape(x["item"]), x.get("system"), x.get("kind"), escape(str(x.get("status"))),
                            escape(str(x.get("reason") or ""))[:160]])
        if "TC-CAP-01" in m.tests():
            self.add("cap", "Capability table (TC-CAP-01)", '<p class="note">Listed, not timed.</p>'
                     + table(["item", "system", "kind", "status", "reason"], cap))
        cal = []
        for s in SYS:
            res = m.result("TC-CAL-01", s, 1) or {}
            if res:
                n = res.get("noop") or {}
                cal.append([NAME[s], fmt(n.get("p50"), 2), fmt(n.get("p99"), 2),
                            ", ".join("%s %s" % (q, "agree" if c.get("agree") else c.get("note", "differ"))
                                      for q, c in (res.get("cross") or {}).items())])
        if cal:
            self.add("cal", "Driver floor (TC-CAL-01)", table(["system", "no-op p50 ms", "no-op p99 ms", "cross-check"], cal))
        fl = {(s, r): m.result("TC-CAL-02", s, r) for r in m.rounds("TC-CAL-02") for s in SYS}
        fl = {k: v for k, v in fl.items() if v}
        if fl:
            from . import floor
            self.add("cal2", "Query-path floor (TC-CAL-02, unscored)", floor.section(fl, NAME))
            self.data["floor"] = floor.summary(fl)

    def gates_reruns(self):
        m = self.m
        rows, bad = [], []
        for u, d in sorted(m.units.items()):
            gl = m.gates(u)
            fails = [x["gate"] for x in gl if x["status"] == "fail"]
            warns = [x["gate"] for x in gl if x["status"] == "warn"]
            if d["status"] == "invalid" or any(x["status"] == "fail" and x.get("blocking", True) for x in gl):
                bad.append(u)       # a non-blocking failure (G-15, G-16) is shown, but the unit stays valid
            org = (m.origins.get(u) or {}).get("stack")
            rows.append(['<a href="#t-%s">%s</a>' % (d["manifest"].get("test", ""), u)
                         + (' <span class="note">(%s)</span>' % escape(org) if org else ""), status_span(d["status"]),
                         len(d["attempts"]), ", ".join(x["gate"] for x in gl if x["status"] == "pass"),
                         '<span class="fail">%s</span>' % ", ".join(fails), '<span class="warn">%s</span>' % ", ".join(warns)])
        self.data["invalid_units"] = bad
        self.add("validity", "Validity gates", '<p class="note">A unit that fails a blocking gate is marked invalid, '
                 'kept and excluded from scoring.</p><p class="note" id="g06">%s</p><p class="note" id="d77">%s</p>%s'
                 % (escape(G06_TEXT), escape(D77_TEXT), self.d80_note()) + table(["unit", "status", "attempts", "pass", "fail", "warn"], rows))
        rr = []
        for u, d in sorted(m.units.items()):
            if len(d["attempts"]) > 1:
                for a in d["attempts"]:
                    rr.append([u, a["attempt"], status_span(a["status"]), a.get("started"), a.get("ended"),
                               ", ".join(a.get("gates_failed") or []), "current" if a["attempt"] == d["current"] else
                               escape((a.get("superseded") or {}).get("label") or "")])
        self.data["reruns"] = len(rr)
        self.add("reruns", "Reruns and attempts", ('<p class="note">Every attempt is kept; the current attempt is '
                 'used for the numbers above.</p>' + table(["unit", "attempt", "status", "started", "ended",
                                                            "gates failed", ""], rr)) if rr else
                 '<p class="note">No unit was rerun.</p>')

    def origins(self):
        """A merged report (obench.report.merge): which stack, conductor run and group ran each unit."""
        o = self.m.origins
        if not o:
            return
        g = self.m.merged.get("groups") or []
        rows = [[escape(str(x.get(k) or "")) for k in ("id", "stack", "conductor_run", "started", "ended", "exit")]
                + [len(x.get("units") or [])] for x in g]
        ur = []
        for u in sorted(o):
            x = o[u]
            ur.append(['<a href="#t-%s">%s</a>' % (escape(x.get("test") or ""), u), status_span(x.get("status") or ""),
                       escape(str(x.get("stack") or "")), escape(str(x.get("conductor_run") or "")),
                       escape(str(x.get("group") or "")),
                       escape(", ".join("%s on %s (%s)" % (a.get("group"), a.get("stack"), a.get("status"))
                                        for a in x.get("also") or []))])
        self.add("origins", "Where each unit ran", '<p class="note">This report merges %d conductor runs of tier %s. '
                 'A test that another group also ran (to read its results) is shown from the group listed here; the '
                 'other copies are named.</p>' % (len(g), escape(str(self.m.merged.get("tier") or "")))
                 + table(["group", "stack", "conductor run", "started", "ended", "exit", "units"], rows)
                 + table(["unit", "status", "stack", "conductor run", "group", "also ran in"], ur))

    def throughput(self):
        """D-71 throughput tests and D-75 saturation evidence: every knee, held rate and peak with the reason its
        sweep stopped; a reading the system did not stop is labelled and not scored."""
        m = self.m
        def sat(d):
            rec = (d or {}).get("saturation") or {}
            slo = float((d or {}).get("slo_p99_ms") or 0)
            t93 = stats.hold_tool_limit(rec, (d or {}).get("steps") or [], slo,
                                        float((d or {}).get("max_error_rate") or 0.001)) if slo else None
            if t93:     # D-93: the reading step's cap was full while it met the target
                b = t93.get("cap_full") or {}
                return escape(t93["label"]) + ('; <span class="note">D-93: cap full at %s (cap %s, %s in flight) while '
                                               'p99 met the target; engine: %s</span>' % (
                                                   escape(str(b.get("step"))), b.get("inflight_cap"),
                                                   b.get("max_inflight"), escape(str(t93.get("engine_label")))))
            bp = bp_note(rec)
            return escape(rec.get("label") or "n/a") + (("; <span class=\"note\">%s</span>" % escape(bp)) if bp else "")
        def knee(res):
            k = stats.knee_at(res.get("steps") or [], float(res.get("slo_p99_ms") or 0),
                              float(res.get("max_error_rate") or 0.001)) if res.get("slo_p99_ms") else None
            if k and k["kind"] == stats.TOOL_LIMIT:
                return "%s <span class=\"note\">(D-93; engine: %s)</span>" % (
                    escape(stats.knee_text(k)), rate_text((res.get("reading") or {}).get("max_rate_at_slo")))
            return rate_text((res.get("reading") or {}).get("max_rate_at_slo"))
        rows = []
        for tid in [t for t in m.tests() if t.startswith("TC-CON-0") and t != "TC-CON-05"]:
            for r in m.rounds(tid):
                for sy in SYS:
                    res = m.result(tid, sy, r) or {}
                    if res.get("steps"):
                        rows.append([tid, NAME[sy], r, knee(res),
                                     escape(str(res.get("stop_reason") or "")), sat(res)])
        body = ""
        if rows:
            body += "<h3>Sweeps: knee and why the sweep stopped</h3>" + table(
                ["test", "system", "round", "knee req/s", "stop reason", "saturation"], rows)
        pr = []
        for r in m.rounds("SAT-PROBE"):
            for sy in SYS:
                res = m.result("SAT-PROBE", sy, r) or {}
                for x in res.get("steps") or []:
                    pr.append([NAME[sy], r, x["step"], fmt(x.get("offered_rps")), fmt(x.get("achieved_rps")),
                               fmt(x.get("p99_ms")), fmt(x.get("lag_p99_ms"), 2), x.get("procs", 1),
                               fmt(x.get("sys_cpu_pct")), fmt(x.get("client_cpu_pct"))])
                if res:
                    pr.append([NAME[sy], r, "<b>limit</b>", "", "", "", "", "", "", sat(res)])
        if pr:
            body += "<h3>Saturation probe (SAT-PROBE)</h3>" + table(
                ["system", "round", "step", "offered", "achieved", "p99 ms", "lag p99 ms", "processes", "system CPU %",
                 "client CPU %"], pr)
        fr = []
        for r in m.rounds("TC-CON-05"):
            for sy in SYS:
                res = m.result("TC-CON-05", sy, r) or {}
                for lv, v in sorted((res.get("levels") or {}).items(), key=lambda kv: float(kv[0])):
                    sh = v.get("ingest_shortfall") or {}
                    fr.append([NAME[sy], r, "%s%%" % lv, fmt(v.get("ingest_rows_s")),
                               fmt((v.get("reading") or {}).get("max_rate_at_slo")),
                               escape(", ".join(v.get("invalid_steps") or [])), escape(sh.get("cause") or ""),
                               sat(v)])
        if fr:
            body += "<h3>Read rate under ingest (TC-CON-05)</h3>" + table(
                ["system", "round", "write level", "ingest rows/s", "max read rate at SLO", "invalid steps",
                 "ingest shortfall", "saturation"], fr)
        ho = []
        for r in m.rounds("TC-HOLD-01"):
            for sy in SYS:
                for src, v in ((m.result("TC-HOLD-01", sy, r) or {}).get("holds") or {}).items():
                    ho.append([NAME[sy], r, src, fmt(v.get("knee_rps")), fmt(v.get("sustained_rps")),
                               escape(v.get("label") or v.get("skipped") or ""), sat(v)])
        if ho:
            body += "<h3>Hold at the knee (TC-HOLD-01)</h3>" + table(
                ["system", "round", "source", "knee req/s", "sustained req/s", "result", "saturation"], ho)
        pk = []
        for r in m.rounds("TC-PEAK-01"):
            for sy in SYS:
                for src, v in ((m.result("TC-PEAK-01", sy, r) or {}).get("peaks") or {}).items():
                    p = v.get("peak") or {}
                    pk.append([NAME[sy], r, src, fmt(p.get("achieved_rps")), fmt(p.get("p99_ms")),
                               fmt(p.get("error_rate"), 4), escape(v.get("stop") or v.get("skipped") or ""), sat(v)])
        if pk:
            body += "<h3>SLO-free peak (TC-PEAK-01)</h3>" + table(
                ["system", "round", "source", "peak req/s", "p99 ms", "error rate", "stopped by", "saturation"], pk)
        if body and str(m.lock.get("plan", {}).get("tuning", "")).startswith("quick"):
            from ..campaign.quick import QUICK_NOTES
            body = "".join('<p class="note"><b>Quick mode:</b> %s</p>' % escape(n) for n in QUICK_NOTES) + body
        if body:
            self.add("throughput", "Throughput and saturation (TC-CON-05, TC-HOLD-01, TC-PEAK-01, SAT-PROBE)",
                     '<p class="note">A knee, held rate or peak counts only if the step above it broke the SLO or '
                     'the error limit, or reached a system limit (CPU >= 85%, search thread pool rejections, disk '
                     'utilisation >= 90%), with the client healthy at that step; otherwise it is labelled "not '
                     'saturated" and not scored (D-75). The throughput tests ran after the round\'s other tests, on the '
                     'same load (D-71).</p>' + body)

    def env_cost(self):
        m = self.m
        lock = m.lock
        prices = m.run.get("prices") or m.env.get("prices") or {}
        rows = [["plan", "%s (%s, hash %s)" % (lock.get("plan", {}).get("name"), lock.get("plan", {}).get("tuning"),
                                              str(lock.get("plan", {}).get("hash", ""))[:12])],
                ["catalog hash", str(lock.get("catalog", {}).get("hash", ""))[:12]],
                ["versions", escape(json.dumps(lock.get("versions") or {}))],
                ["datasets", escape(json.dumps(lock.get("datasets") or {}))],
                ["region", escape(str(m.env.get("region", "")))], ["run state", escape(str(m.state.get("state")))]]
        self.add("env", "Environment and versions", table(["", ""], rows))
        from . import envinfo
        from .. import catalog
        self.add("systems", "Systems, hardware and data", envinfo.run_section(m.path, catalog.REPO_ROOT))
        from . import schemas
        self.add("schemas", "Schemas", schemas.run_section(m.path, catalog.REPO_ROOT))     # D-125
        from . import setup
        self.add("setup", "Setup for comparison", setup.run_section(m.path, catalog.REPO_ROOT)[0])   # D-267
        if prices:
            cr = []
            for s in SYS:
                p = prices.get(s)
                sw = (self.data.get("sweeps") or {})
                qpd = ", ".join("%s %s" % (t, fmt(v.get(s) * 3600 / p)) for t, v in sw.items() if v.get(s) and p)
                ing = self.data.get("ingest", {}).get(s) or []
                ing_cost = (p / 3600.0) * 1e9 / statistics.mean(ing) if ing and p else None
                cr.append([NAME[s], "$%.2f" % p if p else "n/a", qpd or "n/a", "$%.2f" % ing_cost if ing_cost else "n/a"])
            self.add("cost", "Cost and price-performance", table(["system", "SUT $/h", "queries per $ at SLO",
                                                                  "ingest $ per 1B rows"], cr)
                     + '<p class="note">List prices from env.json (dated there); queries per dollar = max rate at SLO x '
                       '3,600 / SUT $/h.</p>')

    def methods(self):
        m = self.m
        out = []
        for tid in m.tests():
            typ = next((u["manifest"].get("type") for u in m.units.values() if u["manifest"].get("test") == tid), "")
            out.append("<h3 id=\"m-%s\">%s: %s</h3><p>%s</p><pre>%s</pre>" % (
                tid, tid, escape(m.test_title(tid)), escape(METHOD.get(typ, "")),
                escape(json.dumps(m.test_params(tid), sort_keys=True, default=str))))
            self.panels.append(self._test_panel(tid, typ))
        self.add("method", "How this was measured", "<h3>Validity gate G-06 and the backpressure rule</h3><p>%s</p>"
                 "<h3>Throughput tests ramp until saturation (D-77)</h3><p>%s</p>"
                 "<h3>Knee search, hold and peak (D-79)</h3><p>%s</p>"
                 "<h3>Knee target of the M-Q sweep (D-80)</h3><p>%s</p>"
                 % (escape(G06_TEXT), escape(D77_TEXT), escape(D79_TEXT), escape(D80_TEXT))
                 + ("<h3>Previous CH layout (%s)</h3><p>%s</p>" % (chlayout.DECISION, escape(chlayout.NOTE))
                    if chlayout.previous(m.lock) else "") + "".join(out))

    def d80_rows(self, tid=None) -> list:
        """[test, system, round, knee target, knee req/s, knee step, first saturated step, secondary reading] of every
        unit with a D-80 knee target (TC-CON-04 on M-Q), and the holds and peaks that took that knee."""
        rows = []
        for u, d in sorted(self.m.units.items()):
            res, man = d["result"] or {}, d["manifest"]
            if tid and man.get("test") != tid:
                continue
            parts = [("", res)] + [(n, v) for k in ("holds", "peaks") for n, v in (res.get(k) or {}).items()
                                   if isinstance(v, dict)]
            for n, v in parts:
                kt = v.get("knee_target")
                if not kt:
                    continue
                rd = v.get("reading") or {}
                sr = v.get("search") or {}
                rows.append([escape(man.get("test", "")), NAME.get(man.get("system"), man.get("system")),
                             man.get("round"), "%s ms (mix %s ms)" % (fmt(kt["knee_p99_ms"], 0),
                                                                     fmt(kt.get("mix_p99_ms"), 0)),
                             fmt(v.get("knee_rps") or v.get("start_rps") or rd.get("max_rate_at_slo")),
                             escape(str((rd.get("best") or {}).get("step") or "-")),
                             escape(str(sr.get("first_saturated_step") or v.get("start_from") or "-")),
                             escape((v.get("secondary") or {}).get("label") or "-")])
        return rows

    def d80_note(self) -> str:
        rows = self.d80_rows()
        if not rows:
            return ""
        return ('<p class="note" id="d80">%s</p>' % escape(D80_TEXT) + table(
            ["test", "system", "round", "knee target", "knee / held / start req/s", "knee step",
             "first saturated", "2 s secondary reading (not scored)"], rows))

    def _test_panel(self, tid, typ):
        m = self.m
        rows, bp, rr, cn, cn_none = [], [], [], [], []
        d80 = self.d80_rows(tid)
        for u, d in sorted(m.units.items()):
            if d["manifest"].get("test") != tid:
                continue
            res = d["result"] or {}
            sy = d["manifest"].get("system")
            if d["manifest"].get("type") in gates_mod.OPEN_LOOP and d.get("dir"):
                from .. import connstats
                if connstats.has_telemetry(d["dir"]):
                    src, steps = connstats.unit_steps(d["dir"], sy)
                    for st, v in sorted(steps.items()):
                        cn.append([u, escape(st), v["requests"], v["new"], fmt(v["new_pct"], 2),
                                   fmt(v.get("connect_p50_ms"), 2), fmt(v.get("connect_p99_ms"), 2)])
                else:
                    cn_none.append(u)
            if typ in ("sweep", "saturation_probe", "sweep_ingest", "peak"):
                if isinstance(res.get("steps"), list) and res.get("steps"):
                    rr.append(ramp_rows(tid, sy, "", res))
                for k in ("levels", "peaks"):
                    for n, v in sorted((res.get(k) or {}).items()):
                        if isinstance(v, dict) and v.get("steps"):
                            rr.append(ramp_rows(tid, sy, "%s %s" % (k[:-1], n), v))
            gl = m.gates(u)
            g6 = next((x for x in gl if x["gate"] == "G-06"), None) or {}
            for st, b in sorted(((g6.get("values") or {}).get("backpressure") or {}).items()):
                bp.append([u, escape(st), escape(b.get("note") or ""), b.get("inflight_cap"), b.get("max_inflight"),
                           fmt(b.get("slot_wait_p50_ms")), fmt(b.get("slot_wait_p95_ms")), fmt(b.get("slot_wait_p99_ms")),
                           fmt(b.get("slot_waited_pct"), 1), fmt(b.get("driver_lag_p99_ms"), 2),
                           fmt(b.get("request_lag_p99_ms")), status_span(g6.get("status") or "")])
            rows.append([u, status_span(d["status"]), len(d["attempts"]),
                         " ".join('%s %s' % (x["gate"], status_span(x["status"])) for x in gl),
                         escape(str(("D-77 FAIL: " + "; ".join(((d["result"] or {}).get("d77") or {}).get("reasons") or []))
                                    if ((d["result"] or {}).get("d77") or {}).get("failed") else
                                    (d["result"] or {}).get("error") or (d["result"] or {}).get("reason") or ""))[:300]])
        return ('<section class="qp" id="t-%s"><a class="close" href="#validity">close &#x2715;</a><h3>%s: %s</h3>'
                '<p>%s</p><pre>%s</pre>%s</section>' % (
                    tid, tid, escape(m.test_title(tid)), escape(METHOD.get(typ, "")),
                    escape(json.dumps(m.test_params(tid), sort_keys=True, default=str)),
                    table(["unit", "status", "attempts", "gates", "note"], rows)
                    + (('<h4>Knee target (D-80)</h4><p class="note">%s</p>' % escape(D80_TEXT) + table(
                        ["test", "system", "round", "knee target", "knee / held / start req/s", "knee step",
                         "first saturated", "2 s secondary reading (not scored)"], d80)) if d80 else "")
                    + (('<h4>Ramp until saturation (D-77)</h4>' + table(
                        ["test", "system", "part", "extra steps", "ramp stop", "saturated at", "reasons", "verdict",
                         "D-77"], rr)) if rr else "")
                    + (('<h4>Steps with the in-flight cap full (G-06, D-76)</h4><p class="note">The client lag G-06 '
                        'judged on these steps is the driver\'s own scheduling lag; the slot wait is system '
                        'backpressure, kept as saturation evidence.</p>' + table(
                            ["unit", "step", "rule", "cap", "max in flight", "slot wait p50 ms", "slot wait p95 ms",
                             "slot wait p99 ms", "% waited", "client lag p99 ms (judged)",
                             "request lag p99 ms (incl. slot wait)", "G-06"], bp)) if bp else "")
                    + (('<h4>New connections per step (beside G-06, not a gate)</h4><p class="note">%s</p>'
                        % escape(CONN_TEXT) + (table(["unit", "step", "measured requests", "opened a connection",
                                                      "% opened", "connect p50 ms", "connect p99 ms"], cn) if cn else "")
                        + ('<p class="note">Not recorded for %s: these records predate the connection telemetry.</p>'
                           % escape(", ".join(cn_none)) if cn_none else "")) if cn or cn_none else "")))

    def query_panels(self):
        cmp_, hot, med = self.data.get("cmp", {}), self.data.get("hot", {}), self.data.get("med", {})
        mixes_of = {}
        for mname, v in self.cat.mixes.items():
            for q in v.get("weights", {}):
                mixes_of.setdefault(q, []).append(mname)
        val = {}
        for r in self.m.rounds("TC-VAL-01"):
            for q, p in ((self.m.validation(r) or {}).get("summary") or {}).items():
                val.setdefault(q, []).append("round %d: %s" % (r, p["outcome"]))
        round1 = (self.m.rounds("TC-SER-01") or [None])[0]
        from . import explain
        ran = explain.ran_texts(getattr(self, "ev", None))     # D-250: the PPL texts the run sent
        ran_ch = explain.ran_ch_texts(getattr(self, "ev", None))     # D-293, D-346: the ClickHouse texts they changed
        for q in self.shown_ids():
            qq = self.cat.get(q)
            e = cmp_.get(q)
            eq = qq.equivalence or {}
            rows = []
            for s in SYS:
                first = ((self.data.get("first") or {}).get(q) or {}).get(s) or {}
                for rnd, r in sorted(((hot.get(q) or {}).get(s) or {}).items()):
                    rows.append([NAME[s], "round %d" % rnd, len(r), fmt(statistics.median(r)),
                                 fmt(stats.pct(r, 90)), p99_label(r), fmt(first.get(rnd))])
            # D-262: a page re-rendered with later code shows the PPL text in the form the run sent it (D-250)
            texts = "<h4>PPL (OS-OPT)</h4><pre>%s</pre>" % escape(explain.as_run_ppl(qq.text("os", "ppl") or "",
                                                                                     ran.get(q), q))
            if qq.text("os", "sql"):
                texts += "<h4>OpenSearch SQL (reported, not scored)</h4><pre>%s</pre>" % escape(qq.text("os", "sql"))
            # the text of the comparison's ClickHouse schema: the ClickStack text in a ClickStack run (D-158), the
            # exporter text in the exporter comparison of an archived run
            from ..systems import NAME as SYS_NAME
            from .model import ch_system
            chs = ch_system()
            ch = qq.text(chs, "chsql") or ""
            for k, v in (qq.macros or {}).items():
                ch = ch.replace("${%s}" % k, v)
            ch = explain.as_run_ch(ch, ran.get(q), q, ran_ch.get(q))    # D-292, D-293: the text of the run's form
            from ..context import targets_for
            tg = targets_for(self.m.env or {}, round1 or 1, run_id=self.m.id)
            texts += "<h4>ClickHouse SQL (%s, database <code>%s</code>)</h4><pre>%s</pre>" % (
                escape(SYS_NAME[chs]), escape(tg["clickstack_database" if chs == "cs" else "clickhouse_database"]),
                escape(ch))
            lab = chlayout.label(q) if chlayout.previous(self.m.lock) else None
            if lab:
                texts += ("<p class=\"note\">CH results of this run: %s. The predicate that ran: <code>%s</code>.</p>"
                          % (escape(lab), escape(chlayout.previous_predicate(q) or "")))
            warm = self.data.get("warm", {}).get(q, {})
            if getattr(self, "ev", None):
                if getattr(self, "ev_html", None) is None:
                    from . import evidence
                    self.ev_html = evidence.query_htmls(self.cat.ids(), self.cat, self.ev, self.ev_agree)[0]
                if self.ev_html.get(q):
                    texts += "<h4>Answer evidence (TC-VAL-01, TC-VAL-02)</h4>" + self.ev_html[q]
            self.panels.append(
                '<section class="qp" id="q-%s"><a class="close" href="#queries">close &#x2715;</a><h3>%s: %s</h3><dl>'
                '<dt>Categories</dt><dd>%s</dd><dt>Intent</dt><dd>%s</dd><dt>Window</dt><dd>%s, ending at a rotated offset '
                'before the fixed dataset end</dd><dt>Selectivity</dt><dd>%s</dd><dt>Equivalence</dt><dd><code>%s</code> '
                '%s</dd><dt>Answer gate</dt><dd>%s</dd><dt>Mixes</dt><dd>%s</dd><dt>Ratio OS-OPT/CH</dt><dd>%s</dd>'
                '<dt>Reading</dt><dd>%s</dd></dl><h4>Hot iterations, round 1 (ms)</h4><p><span class="sw os"></span>'
                'OS-OPT %s</p><p><span class="sw ch"></span>CH %s</p><h4>Warm-up curve (ms)</h4><p>OS-OPT %s</p>'
                '<p>CH %s</p><h4>Per round (ms)</h4>%s%s</section>' % (
                    q, q, escape(qq.title), escape("; ".join(self.cat.category_label(k) for k in qq.categories) or "-"),
                    escape(str(qq.meta.get("intent", ""))), qq.window,
                    escape(str(qq.meta.get("selectivity", ""))), escape(eq.get("rule", "")), escape(eq.get("note", "")),
                    escape(", ".join(val.get(q, ["not run"]))), ", ".join(mixes_of.get(q, [])) or "serial only",
                    "%.2f, 95%% CI [%.2f, %.2f], tie threshold %.0f%%" % (e["ratio"], e["lo"], e["hi"], 100 * e["threshold"])
                    if e else "n/a", escape(self._reading(e)) if e else "n/a",
                    strip(((hot.get(q) or {}).get("os") or {}).get(round1) or [], "os"),
                    strip(((hot.get(q) or {}).get("ch") or {}).get(round1) or [], "ch"),
                    ", ".join(fmt(x) for x in warm.get("os", [])), ", ".join(fmt(x) for x in warm.get("ch", [])),
                    table(["system", "round", "n", "hot median", "p90", "p99", "first-run" + (
                        ", " + serialfail.AFTER_HOT if self.data.get("first_after_hot_pass") else "")], rows), texts))

    def shown_ids(self) -> list:
        """The catalog queries this report lists: every scored one, and an unscored one (D-180) only when the run
        timed or validated it, so the report of a run from before it was added renders as before."""
        seen = set(self.data.get("hot") or {}) | set(self.data.get("first") or {})
        for r in self.m.rounds("TC-VAL-01"):
            seen |= set(((self.m.validation(r) or {}).get("summary") or {}))
        return [q for q in self.cat.ids() if not self.cat.unscored(q) or q in seen]

    def appendix(self):
        rows = [['<a href="#q-%s">%s</a>' % (q, q), "level %d" % self.cat.get(q).level,
                 escape(", ".join(self.cat.category_label(u) for u in self.cat.get(q).use_cases)),
                 escape(self.cat.get(q).title), self.cat.get(q).window,
                 escape(self.cat.get(q).equivalence.get("rule", ""))] for q in self.shown_ids()]
        self.add("appendix", "Appendix A: query list", table(["id", "level", "use cases", "title", "window", "rule"],
                                                             rows))

    def summary(self):
        m, d = self.m, self.data
        o = d.get("overall")
        sw = d.get("sweep_texts", {}).get("TC-CON-01", {})
        sc = d.get("scored")   # test-strategy section 8: count the scored set only, as the geomean beside it does
        cmps = [e for q, e in d.get("cmp", {}).items() if sc is None or q in sc]
        n_os = sum(1 for e in cmps if e["called"] and e["ratio"] < 1)
        n_ch = sum(1 for e in cmps if e["called"] and e["ratio"] > 1)
        n_tie = sum(1 for e in cmps if not e["called"])
        kp = [("%.2fx [%.2f, %.2f]" % (o["geomean"], o["lo"], o["hi"]) if o else "n/a",
               "geomean hot latency ratio OS-OPT/CH over %d scored queries" % (o["n"] if o else 0)),
              ("%d / %d / %d" % (n_os, n_ch, n_tie),
               "scored queries with lower latency on OS-OPT / on CH / no measurable difference"),
              ("%s / %s" % (sw.get("os", "n/a"), sw.get("ch", "n/a")),
               "M-SRE max rate at p99 SLO (req/s), OS-OPT / CH"),
              ("%s" % m.state.get("state"), "run state; %d invalid unit(s), %d rerun attempt row(s)" % (
                  len(d.get("invalid_units", [])), d.get("reruns", 0)))]
        body = '<div class="kpis">' + "".join('<div class="kpi"><div class="v">%s</div><div class="l">%s</div></div>'
                                              % kv for kv in kp) + "</div>"
        if str(m.lock.get("plan", {}).get("tuning", "")).startswith("quick"):
            body = QUICK_STAMP + body
        body += ('<p class="note">Plan %s, tier %s, tuning %s. Results are specific to this benchmark, its data, '
                 'hardware and configuration.%s</p>' % (escape(m.lock.get("plan", {}).get("name", "")),
                                                        escape(str(m.lock.get("plan", {}).get("tier", ""))),
                                                        escape(str(m.lock.get("plan", {}).get("tuning", ""))),
                                                        " <b>All numbers are synthetic (fake backend).</b>" if m.synthetic else ""))
        self.sections.insert(0, ("summary", "Summary", body))
        self.summary_lines = [
            "# Run %s: summary" % m.id, "",
        ] + (["**QUICK MODE: functional check, not for comparison**", ""] if str(
            m.lock.get("plan", {}).get("tuning", "")).startswith("quick") else []) + [
            "- State: %s" % m.state.get("state"),
            "- Plan: %s (tier %s, %s)%s" % (m.lock.get("plan", {}).get("name"), m.lock.get("plan", {}).get("tier"),
                                            m.lock.get("plan", {}).get("tuning"), "; SYNTHETIC (fake backend)" if m.synthetic else ""),
            "- Geomean OS-OPT/CH hot latency ratio: %s" % (("%.2f [%.2f, %.2f] over %d queries" % (
                o["geomean"], o["lo"], o["hi"], o["n"])) if o else "n/a"),
        ]
        for k, v in (d.get("categories") or {}).items():
            self.summary_lines.append("  - %s: %.2f [%.2f, %.2f] (%d)" % (self.cat.category_label(k), v["geomean"], v["lo"],
                                                                          v["hi"], v["n"]))
        for tid, v in (d.get("sweep_texts") or {}).items():
            self.summary_lines.append("- %s max rate at SLO (req/s): OS-OPT %s, CH %s" % (
                tid, v.get("os", "n/a"), v.get("ch", "n/a")))
        self.summary_lines.append("- Invalid units: %s" % (", ".join(d.get("invalid_units", [])) or "none"))
        if d.get("scored") is not None:
            ex = d.get("excluded") or {}
            self.summary_lines.append("- Excluded by the answer gate: %s" % (", ".join(ex.get("answers", [])) or "none"))
            if ex.get("empty"):
                self.summary_lines.append("- Not scored, answers empty on both systems (G-20): %s" % ", ".join(ex["empty"]))
            if ex.get("changed"):
                self.summary_lines.append("- Not scored, query text changed since the round ran (D-147): %s"
                                          % ", ".join(ex["changed"]))
        if (d.get("excluded") or {}).get("failed"):
            self.summary_lines.append("- Not scored, an execution failed on the engine's side in a serial latency unit "
                                      "(D-184): %s" % ", ".join(d["excluded"]["failed"]))
            if (d.get("sensitivity") or {}).get("label"):
                self.summary_lines.append("- Sensitivity reading (D-184, not the headline): %s" % d["sensitivity"]["label"])
        self.summary_lines.append("- Units: %d, rerun attempt rows: %d" % (len(m.units), d.get("reruns", 0)))
        if m.state.get("halted"):
            self.summary_lines.append("- Halted: %s" % m.state["halted"].get("reason"))

    def scope_note(self) -> str:
        """D-78: a reduced tier M plan (m-core) states which tests of the full plan ran at M and which did not."""
        name = str((self.m.lock.get("plan") or {}).get("name") or "")
        if not name.startswith("m-core"):
            return ""
        try:
            from .. import catalog
            from ..plan import read_doc
            full = [t["id"] for f in ("headline-T0.yaml", "throughput.yaml")
                    for t in read_doc(os.path.join(catalog.REPO_ROOT, "plans", f)).get("tests") or []
                    if not t.get("optional")]
        except Exception:  # noqa: BLE001  the note is still useful without the full list
            full = []
        ran = list(self.m.tests())
        missing = [t for t in dict.fromkeys(full) if t not in ran]
        return ("REDUCED M SCOPE (D-78, plan %s): tests run at tier M: %s. Tests of the full plan not run at tier M: %s."
                % (name, ", ".join(ran), ", ".join(missing) or "none"))

    def render(self) -> str:
        import re
        from . import evidence, explain, panel
        from .. import catalog
        panels = "".join(self.panels)
        # the same explanations as the merged report (texts only), opened in the same side panel; this run's own
        # per-test (#t-) and per-query (#q-) panels open there too
        ex = explain.Explainer(catalog.REPO_ROOT, {}, ctx={
            "panels": set(re.findall(r'<section class="qp" id="t-([^"]+)"', panels)),
            "qpanels": set(re.findall(r'<section class="qp" id="q-([^"]+)"', panels)),
            "ran_texts": explain.ran_texts(getattr(self, "ev", None)),                          # D-250
            "ran_ch_texts": explain.ran_ch_texts(getattr(self, "ev", None)),                    # D-293
            "workload": getattr(self.m, "workload", None),                                        # D-363
            "sent_texts": explain.sent_texts(getattr(self, "ev", None))}, round_report=True)
        sections = list(self.sections)
        body = ex.linkify("".join('<h2 id="%s">%s</h2>%s' % (a, escape(t), h) for a, t, h in sections))
        panels = ex.linkify(panels)
        sections.append(("explanations", "Explanations", ""))
        body += '<h2 id="explanations">Explanations</h2>' + ex.appendix()
        toc = "".join('<a href="#%s">%s</a>' % (a, escape(t)) for a, t, _ in sections)
        banner = ('<div class="banner">SYNTHETIC DATA: this run used the fake backend. No number on this page is a '
                  'measurement.</div>' if self.m.synthetic else "")
        if str(self.m.lock.get("plan", {}).get("tuning", "")).startswith("quick"):
            banner += '<div class="banner">QUICK MODE: functional check, not for comparison</div>'
        sc = self.scope_note()
        if sc:
            banner += '<div class="banner">%s</div>' % escape(sc)
        banner += COMPARISONS_MARK
        return ('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
                'content="width=device-width,initial-scale=1"><title>observability benchmark report %s</title>'
                '<style>%s</style></head><body class="%s">%s<header class="top" id="top"><h1>OpenSearch Optimized engine '
                'vs open-source ClickHouse: observability benchmark</h1><div class="sub">Run %s, built from the run '
                'directory by obench report; CH on this page: open-source ClickHouse, %s</div></header>%s<div '
                'class="layout"><nav class="toc">%s</nav><main>%s'
                '<div class="qpanels">%s</div></main></div>%s%s</body></html>' % (
                    escape(self.m.id), CSS + explain.CSS + panel.CSS + evidence.CSS, "synthetic" if self.m.synthetic else "",
                    panel.top_bar("Run " + self.m.id, howto=False), escape(self.m.id),
                    escape(_ch_long()), banner, toc, body, panels,
                    panel.PANEL, panel.script()))


def _failed_note(order, eligible, changed=(), empty=()) -> str:
    """The round page's note on the queries with a failed execution (D-184), in catalog order `order`. D-258: a query
    the answer gate did not keep is not scored for that reason and is named apart; so is one left out for a changed
    text (D-147, D-250's mixed forms) or empty answers (G-20), with that reason. `eligible` None: no answer gate ran."""
    fk = [q for q in order if eligible is None or q in eligible]
    rest = [q for q in order if q not in fk]
    ch, em = set(changed), set(empty) - set(changed)
    why = (("the catalog text changed since the round ran (D-147)", [q for q in rest if q in ch]),
           ("the answers were empty on both systems (G-20)", [q for q in rest if q in em]))
    fo = [q for q in rest if q not in ch | em]
    out = []
    if fk:
        out.append("Not scored because an execution failed on the engine's side in a serial latency unit (D-184; "
                   "listed below, with a sensitivity reading): %s." % ", ".join(fk))
    if fo:
        out.append("Not kept by the answer gate, and an execution failed as well (listed below): %s." % ", ".join(fo))
    for w, qs in why:
        if qs:
            out.append("Not scored because %s, and an execution failed as well (listed below): %s." % (
                w, ", ".join(qs)))
    return " ".join(out)


def _ch_long() -> str:
    """D-261: the schema CH stands for in this comparison ("ClickStack schema"), as the merged report's header
    names it."""
    from ..systems import LONG_NAME
    from .model import ch_system
    return LONG_NAME[ch_system()].split(", ", 1)[1]


def _known_accounts(m: RunModel, extra=()) -> dict:
    """D-191: the fill map (obench.redact.fills) for values the run's captures masked as `<account>`, from the
    run's unmasked env.json (env_path) when it is readable here; else empty (the values stay as recorded)."""
    from ..redact import fills
    from ..rundir import read_json as rj
    ep = m.run.get("env_path")
    return fills(rj(ep, {}) or {}) if ep and os.path.exists(ep) else {}


COMPARISONS_MARK = "<!--obench-comparisons-->"


def _headline(rep: dict) -> str:
    o = (rep or {}).get("overall")
    return ("%.2f [%.2f, %.2f] over %d scored queries" % (o["geomean"], o["lo"], o["hi"], o["n"])) if o else "n/a"


def build(run_path: str, out_dir: str | None = None, known_accounts=(), recorded_gates: bool = False) -> str:
    """Write the run's reports, one per comparison. A run of OS-OPT and ClickHouse (ClickStack) has one: report/ (or
    out_dir). A run recorded with both ClickHouse schemas keeps two: OS-OPT / exporter in report/ and OS-OPT /
    ClickStack in report-clickstack/ beside it, each opening with both headline figures (no combined figure). Each
    has index.html, summary.md and report.json. Returns the path of the primary report's index.html. D-417: a run
    on a general-engine domain names its OpenSearch system OS-GEN (report.osengine)."""
    from ..systems import os_engine
    from .osengine import run_mode
    with os_engine(run_mode(run_path)):
        return _build_runs(run_path, out_dir, known_accounts, recorded_gates)


def _build_runs(run_path: str, out_dir: str | None, known_accounts, recorded_gates: bool) -> str:
    from ..redact import scrub_str
    from .model import ch_schema, comparisons, report_dir
    base = out_dir or os.path.join(os.path.abspath(run_path), "report")
    probe = RunModel(run_path, load_catalog=False)
    cmp_ = comparisons(probe.has_system("ch"), probe.has_system("cs"))
    systems = [s for s, _ in cmp_]
    built = {}
    for s, both in cmp_:
        with ch_schema(s, both):
            out = report_dir(base)
            built[s] = (out, _build_one(run_path, out, known_accounts, recorded_gates, s))
    if len(systems) == 1:
        (out, (p, known)), = built.values()
        with open(p, encoding="utf-8") as f:
            txt = f.read()
        with open(p + ".tmp", "w", encoding="utf-8") as f:
            f.write(txt.replace(COMPARISONS_MARK, "", 1))
        os.replace(p + ".tmp", p)
        _relabel_external(run_path, [out])
        return p
    reps = {s: read_json(os.path.join(out, "report.json"), {}) or {} for s, (out, _) in built.items()}
    from ..systems import NAME as SYS_NAME
    names = {s: os.path.basename(built[s][0].rstrip("/")) for s in built}
    for s, (out, (p, known)) in built.items():
        items = []
        for t in systems:
            href = "index.html" if t == s else "../%s/index.html" % names[t]
            items.append('<li>OS-OPT / %s: geomean hot latency ratio %s%s</li>' % (
                escape(SYS_NAME[t]), escape(_headline(reps[t])),
                "" if t == s else ' (<a href="%s">report</a>)' % href))
        html_ = ('<div class="banner">Two comparisons, each scored on its own (no combined figure): this report is '
                 'OS-OPT / %s; CH on this page means that schema.<ul>%s</ul></div>' % (
                     escape(SYS_NAME[s]), "".join(items)))
        with open(p, encoding="utf-8") as f:
            txt = f.read()
        txt = txt.replace(COMPARISONS_MARK, scrub_str(html_, known), 1)
        with open(p + ".tmp", "w", encoding="utf-8") as f:
            f.write(txt)
        os.replace(p + ".tmp", p)
        sp = os.path.join(out, "summary.md")
        if os.path.exists(sp):
            with open(sp, encoding="utf-8") as f:
                md = f.read()
            md += "\n## Both comparisons\n\n" + "".join("- OS-OPT / %s: %s\n" % (SYS_NAME[t], _headline(reps[t]))
                                                         for t in systems)
            with open(sp, "w", encoding="utf-8") as f:
                f.write(scrub_str(md, known))
    _relabel_external(run_path, [out for out, _ in built.values()])
    return built["ch"][1][0]


def _relabel_external(run_path: str, outs: list) -> None:
    """D-171: a run on an external OpenSearch domain names it by its label in its report pages (report.extos), with
    the banner on its declared hardware; a run on a domain of its own stack whose spec pins a label is named by it
    (nothing else changes); any other run is left as written."""
    from . import extos
    from ..systems import os_mode
    from . import ossystem
    env = extos.env_of(run_path)
    lab = ossystem.label(ossystem.of_runs([{"path": run_path, "run_id": os.path.basename(
        os.path.normpath(str(run_path)))}])) or extos.label(env)    # D-453: the job's os_system first
    if not lab:
        _relabel_engine(outs, os_mode())
        return
    ext = extos.is_external(env)
    for out in outs:
        for f in ("index.html", "summary.md"):
            extos.relabel_file(os.path.join(out, f), lab, ext)
        p = os.path.join(out, "index.html")
        if ext and os.path.exists(p):
            with open(p, encoding="utf-8") as fh:
                txt = fh.read()
            if "</header>" in txt and extos.DECLARED not in txt.split("</header>", 1)[0]:
                txt = txt.replace("</header>", "</header>" + extos.note_html(env), 1)
                with open(p + ".tmp", "w", encoding="utf-8") as fh:
                    fh.write(txt)
                os.replace(p + ".tmp", p)
    _relabel_engine(outs, os_mode())


def _relabel_engine(outs: list, mode) -> None:
    """D-417: a run on a general-engine domain names its OpenSearch system OS-GEN in its pages (after a D-171
    label, which replaces the short name); an OPTIMIZED run's pages are left as written."""
    from . import osengine
    for out in outs:
        for f in ("index.html", "summary.md"):
            osengine.relabel_file(os.path.join(out, f), mode)


def _build_one(run_path: str, out: str, known_accounts, recorded_gates: bool, ch_sys: str) -> tuple:
    """One comparison's report into `out` (inside model.ch_schema(ch_sys)). Every output goes through
    obench.redact.scrub: account ids are kept, and a value the run's captures masked as `<account>` is filled from
    the run's env.json where it records it (D-191). Returns (index.html path, the fill map)."""
    from ..redact import scrub, scrub_str
    m = RunModel(run_path, recorded_gates=recorded_gates)
    known = _known_accounts(m, known_accounts)
    r = Report(m)
    from . import evidence
    try:
        r.ev = evidence.load_run(m.path, m.cat) if m.cat else []
    except Exception as e:  # noqa: BLE001  the report builds without the evidence; the reason is shown
        r.ev, r.ev_error = [], "%s: %s" % (type(e).__name__, e)
    r.ev_agree = evidence.agreement(r.ev)
    evidence.raw_plan(r.ev, known)        # D-130: the raw page that holds each set, which its links point at
    r.serial()
    r.first_cold()
    r.sweeps()
    r.dash_alerts()
    r.ingest_storage()
    r.ingest_same()
    r.fresh_mix()
    r.window_iso_soak_lim_scl()
    r.throughput()
    r.answers()
    r.gates_reruns()
    r.env_cost()
    r.methods()
    r.query_panels()
    r.appendix()
    r.origins()
    r.summary()
    os.makedirs(out, exist_ok=True)
    # render everything first, then replace the files: a failure leaves the previous report (or none), never a
    # truncated index.html that the archive would publish as the run's report
    from . import osident
    page, kept = osident.protect(r.render())          # D-188: the domain ARN of the identity block keeps its account
    html = osident.restore(scrub_str(page, known), kept)
    summary = scrub_str("\n".join(r.summary_lines) + "\n", known)
    p = os.path.join(out, "index.html")
    if r.ev:
        evidence.write_json(out, r.ev, known)
    evidence.write_raw(out, r.ev, known)              # D-130: raw-<qid>.html, linked from the evidence; drops stale ones
    for name, body in (("index.html", html), ("summary.md", summary)):
        tmp = os.path.join(out, name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(body)
        os.replace(tmp, os.path.join(out, name))
    cmp_ = {q: {k: v for k, v in e.items() if not k.startswith("_")} for q, e in r.data.get("cmp", {}).items()}
    write_json(os.path.join(out, "report.json"), scrub({"run_id": m.id, "per_query": cmp_, "categories": r.data.get("categories"),
                                                  "overall": r.data.get("overall"), "sweeps": r.data.get("sweeps"),
                                                  "invalid_units": r.data.get("invalid_units"),
                                                  "excluded": r.data.get("excluded"),
                                                  **({"serial_failures": r.data["serial_failures"],
                                                      "sensitivity": r.data.get("sensitivity")}
                                                     if r.data.get("serial_failures") else {}),
                                                  "synthetic": m.synthetic, "ch_system": ch_sys,
                                                  "ch_layout": {"previous": chlayout.previous(m.lock), "labels": {
                                                      q: chlayout.label(q) for q in cmp_ if chlayout.label(q)}}
                                                  if chlayout.previous(m.lock) else {"previous": False},
                                                  "origins": m.origins or None}, known))
    return p, known
