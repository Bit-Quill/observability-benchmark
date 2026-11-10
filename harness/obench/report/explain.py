# SPDX-License-Identifier: Apache-2.0
"""Explanations of the merged campaign report: every test group, test, query, gate, decision and mix id on the page
opens an explanation, so the page explains itself without the repository.

Each id has ONE entry in the page's "Explanations" appendix. The entry is a native HTML popover element
(`<div popover>`): closed, it is shown in place as an appendix entry (print, and browsers without popovers, read it
there); opened by a trigger, the browser shows the same element in the top layer. A trigger is a
`<button popovertarget>` and, beside it, a link to the entry, shown instead of the button in print and where the
browser has no popover support. No JavaScript, no external request.

Sources, all read at build time: docs/test-purpose.md (what, why, pass; gate meanings), docs/test-plan.md sections 7
and 11 (procedure, metrics; gate thresholds), docs/decisions.md (decision rows), queries/catalog/*.yaml (mixes,
rotation, unsupported forms), tools/workloads_appendix.py --json (query templates, the texts rendered for round 1,
the facts of each query and test). Every number comes from the report's own JSON (campaign-report.json): each one
is written as <span class="xv" data-j="path"> so a test can compare it with the JSON.
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import tempfile
from html import escape

NAME = {"os": "OS-OPT", "ch": "CH", "both": "both"}
SEP = "|"

CSS = """
.xr{font:inherit;color:var(--os);background:none;border:0;border-bottom:1px dotted var(--os);padding:0;margin:0;
cursor:pointer;line-height:inherit}.xr:hover,.xr:focus-visible{background:var(--code);outline:1px solid var(--os)}
.xa{display:none;color:var(--os)}a.xs text{fill:var(--os)}a.xs:hover text{text-decoration:underline}
@supports not selector(:popover-open){.xr{display:none}.xa{display:inline}}
.xp{display:block;position:static;inset:auto;width:auto;height:auto;max-width:none;margin:10px 0;padding:8px 12px;
overflow:visible;color:var(--fg);background:var(--panel);border:1px solid var(--border);border-radius:6px}
.xp:target{outline:2px solid var(--os)}.xp h3{margin:0 0 4px;font-size:15px}.xp h4{margin:10px 0 4px;font-size:13px}
.xp dl{display:grid;grid-template-columns:150px 1fr;gap:3px 12px;margin:4px 0}.xp dt{color:var(--muted)}.xp dd{margin:0}
.xp .xk{color:var(--muted);font-size:12px;margin:0 0 6px}.xp pre{max-height:none}.xp .xc{display:none;float:right;
font:inherit;font-size:12px;color:var(--fg);background:var(--code);border:1px solid var(--border);border-radius:4px;
padding:1px 8px;cursor:pointer}
.xp:popover-open{position:fixed;inset:auto;top:5vh;left:50%;transform:translateX(-50%);width:min(860px,94vw);
max-height:88vh;overflow:auto;margin:0;padding:14px 20px 24px;border:2px solid var(--border);
box-shadow:0 8px 40px rgba(0,0,0,.35);z-index:100}
.xp:popover-open .xc{display:inline}.xp::backdrop{background:rgba(0,0,0,.25)}
h3.grp{font-size:17px;margin:28px 0 4px;padding-top:6px;border-top:1px dashed var(--border)}h4.tst{font-size:16px;margin:18px 0 6px}
.xgroups{line-height:2}
@media print{.xr{display:none}.xa{display:inline;color:inherit}.xp{break-inside:avoid-page}}
"""


# ---------------------------------------------------------------------------------------------- sources
def _md(s) -> str:
    """Inline markdown of a source cell to HTML: `code`, **bold**, [text](target) as text; everything escaped."""
    s = "" if s is None else str(s)
    out, i = [], 0
    for m in re.finditer(r"`([^`]+)`", s):
        out.append(_md_plain(s[i:m.start()]))
        out.append("<code>%s</code>" % escape(m.group(1)))
        i = m.end()
    out.append(_md_plain(s[i:]))
    return "".join(out)


def _md_plain(s):
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = escape(s.replace("\\|", "|"))
    return re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", s)


def _cells(ln):
    return [x.strip() for x in re.split(r"(?<!\\)\|", ln.strip().strip("|"))]


def decisions(root) -> dict:
    out = {}
    try:
        text = open(os.path.join(root, "docs", "decisions.md"), encoding="utf-8").read()
    except OSError:
        return out
    for ln in text.splitlines():
        if ln.startswith("| D-"):
            c = _cells(ln)
            if len(c) >= 5:
                out[c[0]] = {"date": c[1], "decision": c[2], "alternatives": c[3], "reason": c[4]}
    return out


def gate_rows(root) -> dict:
    """docs/test-plan.md section 11: {G-xx: {name, threshold, evidence}}."""
    out, on = {}, False
    try:
        text = open(os.path.join(root, "docs", "test-plan.md"), encoding="utf-8").read()
    except OSError:
        return out
    for ln in text.splitlines():
        if ln.startswith("## "):
            on = ln.startswith("## 11.")
            continue
        if on and ln.startswith("| G-"):
            c = _cells(ln)
            m = re.match(r"^(G-\d{2})\s*(.*)$", c[0])
            if m and len(c) >= 3:
                out[m.group(1)] = {"name": m.group(2), "threshold": c[1], "evidence": c[2]}
    return out


def appendix_json(root) -> dict:
    """tools/workloads_appendix.py --json, run on this tree (the same records Mission Control shows)."""
    tool = os.path.join(root, "tools", "workloads_appendix.py")
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "wa.json")
        subprocess.run([sys.executable, tool, "--json", out], cwd=root, check=True, capture_output=True,
                       timeout=600)
        with open(out, encoding="utf-8") as f:
            return json.load(f)


def _yaml(p):
    import yaml
    try:
        with open(p, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except OSError:
        return {}


# ---------------------------------------------------------------------------------------------- values
def fmtv(v) -> str:
    """How a JSON number is written in an explanation (the test re-formats the JSON value the same way)."""
    if isinstance(v, bool) or v is None:
        return str(v)
    if isinstance(v, int):
        return "{:,}".format(v)
    if isinstance(v, float):
        if not math.isfinite(v):
            return "n/a"
        a = abs(v)
        return "{:,.1f}".format(v) if a >= 100 else "%.2f" % v if a >= 1 else "%.4g" % v
    return str(v)


def jget(doc, path):
    cur = doc
    for k in path.split(SEP):
        if isinstance(cur, list):
            cur = cur[int(k)]
        else:
            cur = cur[k]
    return cur


def _isnum(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and (not isinstance(v, float) or math.isfinite(v))


# ---------------------------------------------------------------------------------------------- groups
GROUPS = (
    ("serial", "Serial latency",
     "Each query alone, one at a time, on an otherwise idle cluster: hot latency, first-run latency, run-to-run "
     "noise, cold caches, time-range and volume scaling, and the round-trip floor under every latency.",
     ("TC-SER-01", "TC-SER-02", "TC-AA-01", "TC-SER-03", "TC-WIN-01", "TC-SCL-01", "TC-SCL-02", "TC-CAL-01")),
    ("throughput", "Throughput: sweeps, holds and peaks",
     "Open-loop rate sweeps over a query mix: the highest rate whose p99 meets the target (the knee), whether that "
     "rate holds for 20 minutes, the peak without a latency target, read capacity under ingest, and the probe that "
     "shows the load clients can drive each system to its limit.",
     ("SAT-PROBE", "TC-CON-01", "TC-CON-02", "TC-CON-03", "TC-CON-03S", "TC-CON-04", "TC-CON-05", "TC-HOLD-01",
      "TC-HOLD-01S", "TC-PEAK-01", "TC-PEAK-01S", "TC-SOAK-01")),
    ("workload", "Workload shapes",
     "Queries while data is written, how soon new rows are visible, dashboards that refresh many panels at once, "
     "alert rules on a schedule, and whether heavy queries slow everyone else down.",
     ("TC-MIX-01", "TC-FRS-01", "TC-DSH-01", "TC-ALR-01", "TC-ISO-01", "TC-LIM-01")),
    ("ingest", "Ingest and storage",
     "The bulk load of the round's data into both engines from the same files, its row identity check, and the "
     "stored size of the loaded data.",
     ("TC-ING-01", "TC-STO-01")),
    ("validity", "Validity and qualification",
     "What makes a number comparable: identical ClickHouse hosts and clients, pinned versions and settings, the same "
     "answer on both engines, and the forms one engine cannot express. A unit that fails a blocking gate is invalid "
     "and not scored.",
     ("COMPAT", "TC-ENV-01", "TC-ENV-02", "TC-ENV-03", "TC-ENV-04", "TC-VAL-01", "TC-VAL-02", "TC-CAP-01")),
    ("cost", "Cost and price-performance",
     "The on-demand list price of each round (both systems and the clients) and what the measured rates cost.", ()),
    ("mixes", "Query mixes",
     "The weighted query mixes the sweeps, holds and peaks draw their requests from (queries/catalog/mixes.yaml).",
     ()),
)
SUITES = ("S", "A", "L", "Q")


def group_of(tid: str) -> str:
    for k, _, _, tests in GROUPS:
        if tid in tests:
            return k
    return "other"


# ---------------------------------------------------------------------------------------------- the explainer
class Explainer:
    def __init__(self, root: str, doc: dict, ctx: dict | None = None, wa: dict | None = None):
        """doc: the campaign-report.json dict; ctx: {current: [unit dicts], plans: {run: plan name},
        titles: {test: title}, roles: {run: role text}}."""
        from .. import catalog
        self.root, self.doc, self.ctx = root, doc, ctx or {}
        self.wa = wa if wa is not None else appendix_json(root)
        self.dec = decisions(root)
        self.gates = gate_rows(root)
        self.mixes = (_yaml(os.path.join(root, "queries", "catalog", "mixes.yaml")).get("mixes") or {})
        self.params = _yaml(os.path.join(root, "queries", "catalog", "params.yaml"))
        try:
            self.cat = catalog.load()
        except Exception:  # noqa: BLE001  the explanations still build without the unsupported notes
            self.cat = None
        tests = set(self.wa.get("test_purpose") or {}) | set(self.wa.get("tests") or {}) | set(
            (doc.get("tests") or {}).get("tests_ran") or [])
        self.keys = {}
        for t in tests:
            self.keys[t] = "test"
        for q in self.wa.get("queries") or {}:
            self.keys[q] = "query"
        for g in set(self.wa.get("gate_meaning") or {}) | set(self.gates):
            self.keys[g] = "gate"
        for d in self.dec:
            self.keys[d] = "decision"
        for m in self.mixes:
            self.keys[m] = "mix"
        self.keys["H-30"] = "rule"
        alt = "|".join(re.escape(k) for k in sorted(self.keys, key=lambda k: (-len(k), k)))
        self.rx = re.compile(r"(?<![\w-])(%s)(?![\w-])" % alt) if alt else None
        self.used = []            # keys whose entry the page needs, in first-use order
        self.used_set = set()

    # -------------------------------------------------------------------------------- triggers
    @staticmethod
    def dom(key: str) -> str:
        return "x-" + re.sub(r"[^A-Za-z0-9_-]", "-", key)

    def use(self, key):
        if key not in self.used_set:
            self.used_set.add(key)
            self.used.append(key)

    def trig(self, key: str, label: str | None = None, escaped: bool = False) -> str:
        """A trigger for an entry: the popover button and the appendix link (shown in print / without popovers)."""
        self.use(key)
        d = self.dom(key)
        lab = label if escaped and label is not None else escape(label if label is not None else key)
        return ('<button type="button" class="xr" popovertarget="%s">%s</button><a class="xa" href="#%s">%s</a>'
                % (d, lab, d, lab))

    def text(self, s: str) -> str:
        """Plain text with every known id turned into a trigger (s must already be HTML-escaped)."""
        if not self.rx or not s:
            return s
        return self.rx.sub(lambda m: self.trig(m.group(1)), s)

    def md(self, s) -> str:
        return self.linkify(_md(s))

    def v(self, path: str, nd=None) -> str:
        """A number from the report JSON, tagged with its path."""
        try:
            val = jget(self.doc, path)
        except (KeyError, IndexError, TypeError, ValueError):
            return "-"
        if val is None:
            return "-"
        if not _isnum(val):
            return escape(str(val))
        return '<span class="xv" data-j="%s">%s</span>' % (escape(path), fmtv(val))

    # -------------------------------------------------------------------------------- linkify a whole page
    SKIP = ("style", "title", "a", "button", "pre", "code", "script", "textarea", "svg")
    TAG = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9]*)\b[^>]*?(/?)>")

    def linkify(self, html: str) -> str:
        """Every known id in a text node becomes a trigger, outside links, buttons, code, styles and SVG; an SVG
        query label (<text class="ql">) becomes a link to its entry; a link to a test panel (#t-ID) a trigger."""
        if not self.rx:
            return html
        html = re.sub(r"<!--x:([^=>]+?)(?:=(.*?))?-->", lambda m: self.trig(m.group(1), m.group(2), escaped=True),
                      html)
        html = re.sub(r'<a href="#t-([^"]+)">([^<]+)</a>',
                      lambda m: self.trig(m.group(1)) if m.group(1) == m.group(2) and m.group(1) in self.keys
                      else m.group(0), html)
        out, depth, pos = [], {k: 0 for k in self.SKIP}, 0
        ql = None
        for m in re.finditer(r"<!--.*?-->|<[^>]+>", html, re.S):
            txt = html[pos:m.start()]
            if txt:
                if ql is not None:
                    k = txt.strip()
                    if k in self.keys and depth["a"] == 0:
                        self.use(k)
                        out.append('<a class="xs" href="#%s">%s%s' % (self.dom(k), ql, txt))
                        ql = "open"
                    else:
                        out.append(ql + txt)
                        ql = None
                elif not any(depth.values()):
                    out.append(self.text(txt))
                else:
                    out.append(txt)
            tag = m.group(0)
            pos = m.end()
            t = self.TAG.match(tag)
            if ql is not None and ql != "open":      # a <text class="ql"> with no text after it
                out.append(ql)
                ql = None
            if t:
                name = t.group(2).lower()
                if name == "text" and not t.group(1) and 'class="ql"' in tag and depth["a"] == 0:
                    ql = tag
                    continue
                if name == "text" and t.group(1) and ql == "open":
                    out.append(tag + "</a>")
                    ql = None
                    continue
                if name in depth and not t.group(3):
                    depth[name] += -1 if t.group(1) else 1
                    depth[name] = max(depth[name], 0)
            out.append(tag)
        rest = html[pos:]
        out.append(self.text(rest) if rest and not any(depth.values()) else rest)
        return "".join(out)

    # -------------------------------------------------------------------------------- entries
    def appendix(self) -> str:
        """Every entry the page used, and every entry those use (to closure), in kind and id order."""
        done, html = set(), {}
        while True:
            todo = [k for k in self.used if k not in done]
            if not todo:
                break
            for k in todo:
                done.add(k)
                html[k] = self.entry(k)
        order = {"group": 0, "suite": 1, "test": 2, "query": 3, "mix": 4, "gate": 5, "decision": 6, "rule": 7,
                 "rotation": 8}
        keys = sorted(html, key=lambda k: (order.get(self.kind(k), 9), _natural(k)))
        return ('<p class="note">One entry per id used on this page: test groups, suites, tests, queries, mixes, '
                'gates, decisions and rules. Every id on the page opens its entry; in print and in browsers '
                'without popovers the id links here. Texts come from the repository at build time; numbers from '
                'this report\'s campaign-report.json.</p>' + "".join(html[k] for k in keys))

    def kind(self, key):
        if key.startswith("grp:"):
            return "group"
        if key.startswith("suite:"):
            return "suite"
        if key == "rotation":
            return "rotation"
        return self.keys.get(key, "other")

    def _wrap(self, key, title, kind_line, body):
        d = self.dom(key)
        return ('<div class="xp" id="%s" popover><button type="button" class="xc" popovertarget="%s" '
                'popovertargetaction="hide">close &#x2715;</button><h3>%s</h3><p class="xk">%s</p>%s</div>'
                % (d, d, title, self.linkify(kind_line), self.linkify(body)))

    def entry(self, key) -> str:
        k = self.kind(key)
        fn = {"group": self.e_group, "suite": self.e_suite, "test": self.e_test, "query": self.e_query,
              "mix": self.e_mix, "gate": self.e_gate, "decision": self.e_decision, "rule": self.e_rule,
              "rotation": self.e_rotation}.get(k)
        return fn(key) if fn else self._wrap(key, escape(key), "unknown id", "")

    # ---- units of the report
    def _units(self, tid=None):
        return [u for u in ((self.doc.get("tests") or {}).get("gates") or {}).get("units") or []
                if tid is None or u.get("test") == tid]

    def _unit_index(self):
        return {(u["round"], u["test"], u["system"]): i for i, u in enumerate(self._units())}

    def _status_counts(self, tests):
        per = {}
        for u in self._units():
            if u.get("test") in tests:
                per.setdefault(u["system"], {}).setdefault(u["status"], 0)
                per[u["system"]][u["status"]] += 1
        return per

    def _status_line(self, tests):
        per = self._status_counts(tests)
        if not per:
            return '<p class="note">No unit of these tests ran in this campaign.</p>'
        return "<dl>%s</dl>" % "".join("<dt>%s units</dt><dd>%s</dd>" % (NAME.get(s, s), escape(", ".join(
            "%s %d" % kv for kv in sorted(c.items())))) for s, c in sorted(per.items(), key=lambda kv: kv[0] != "os"))

    # ---- group
    def e_group(self, key):
        g = key.split(":", 1)[1]
        spec = next((x for x in GROUPS if x[0] == g), None)
        if spec is None:
            return self._wrap(key, escape(g), "test group", "")
        _, title, desc, tests = spec
        ran = (self.doc.get("tests") or {}).get("tests_ran") or []
        mine = [t for t in ran if t in tests]
        body = ["<p>%s</p>" % self.text(escape(desc))]
        if mine:
            body.append("<h4>Tests in this group that ran</h4><p>%s</p>" % ", ".join(self.trig(t) for t in mine))
            nr = [x["test"] for x in (self.doc.get("tests") or {}).get("not_run") or [] if x.get("test") in tests]
            if nr:
                body.append('<p class="note">Defined but not run at this tier: %s.</p>' % ", ".join(
                    self.trig(t) for t in nr))
        body.append("<h4>Result per system</h4>" + self._group_summary(g, mine))
        return self._wrap(key, escape(title), "test group", "".join(body))

    def _group_summary(self, g, tests):
        pt = (self.doc.get("tests") or {}).get("per_test") or {}
        rows = []
        if g == "serial":
            rows.append(("OS-OPT/CH geomean latency ratio, all queries", "%s (between-round spread %s)" % (
                self.v("merged|overall|geomean"), self.v("merged|overall|spread"))))
            for su in sorted((self.doc.get("merged") or {}).get("suites") or {}):
                rows.append(("suite %s" % su, self.v("merged|suites|%s|geomean" % su)))
            for s in ("os", "ch"):
                if s in (pt.get("TC-CAL-01") or {}):
                    rows.append(("%s no-op round trip p50 (TC-CAL-01)" % NAME[s],
                                 "%s ms" % self.v("tests|per_test|TC-CAL-01|%s|geomean_p50" % s)))
        elif g == "throughput":
            sw = pt.get("sweeps") or {}
            for t in tests:
                for s in ("os", "ch"):
                    if "merged" in ((sw.get(t) or {}).get(s) or {}):
                        rows.append(("%s %s knee (geomean over rounds)" % (t, NAME[s]), "%s req/s" % self.v(
                            "tests|per_test|sweeps|%s|%s|merged|geomean_knee_rps" % (t, s))))
                    elif t == "SAT-PROBE" and s in (pt.get(t) or {}):
                        rows.append(("SAT-PROBE %s (geomean)" % NAME[s], "%s req/s" % self.v(
                            "tests|per_test|SAT-PROBE|%s|geomean" % s)))
        elif g == "ingest":
            for s in ("os", "ch"):
                if s in (pt.get("TC-ING-01") or {}):
                    rows.append(("%s ingest, mean over rounds" % NAME[s], "%s rows/s" % self.v(
                        "tests|per_test|TC-ING-01|%s|mean_rows_per_s" % s)))
            for t in sorted(pt.get("TC-STO-01") or {}):
                s, tgt = t.split("/", 1)
                rows.append(("%s %s stored" % (NAME.get(s, s), tgt), "%s bytes/row" % self.v(
                    "tests|per_test|TC-STO-01|%s|mean_bytes_per_row" % t)))
        elif g == "cost":
            cost = (self.doc.get("tests") or {}).get("cost") or {}
            for r in sorted(cost):
                rows.append(("round %s" % r, "$%s over %s h ($%s/h)" % (self.v("tests|cost|%s|usd" % r), self.v(
                    "tests|cost|%s|hours" % r), self.v("tests|cost|%s|usd_per_h" % r))))
                for s in ("os", "ch"):
                    rows.append(("round %s %s queries per $ at the TC-CON-04 knee" % (r, NAME[s]), self.v(
                        "tests|cost|%s|queries_per_usd_at_knee|%s" % (r, s))))
        elif g == "mixes":
            return "<p>%s</p>" % ", ".join(self.trig(m) for m in self.mixes)
        out = ("<dl>%s</dl>" % "".join("<dt>%s</dt><dd>%s</dd>" % (self.text(escape(a)), b) for a, b in rows)
               if rows else "")
        return out + (self._status_line(tests) if tests else "")

    # ---- suite
    def e_suite(self, key):
        su = key.split(":", 1)[1]
        qs = [q for q in (self.wa.get("queries") or {}) if q[0] == su]
        qs.sort(key=_natural)
        persona = sorted({(self.wa["queries"][q].get("persona") or "") for q in qs})
        body = "<p>Persona: %s. %d queries: %s.</p>" % (escape(", ".join(persona)), len(qs),
                                                        ", ".join(self.trig(q) for q in qs))
        if su in ((self.doc.get("merged") or {}).get("suites") or {}):
            body += ("<h4>Result</h4><dl><dt>OS-OPT/CH geomean latency ratio</dt><dd>%s (spread %s; per round %s)"
                     "</dd></dl><p class=\"note\">Ratio of the TC-SER-01 hot medians; below 1: OS-OPT lower "
                     "latency.</p>" % (self.v("merged|suites|%s|geomean" % su), self.v("merged|suites|%s|spread" % su),
                                       ", ".join(self.v("merged|suites|%s|per_stack|%d" % (su, i)) for i in range(len(
                                           self.doc["merged"]["suites"][su].get("per_stack") or [])))))
        return self._wrap(key, "Suite %s" % escape(su), "query suite (test group)", body)

    # ---- test
    def e_test(self, tid):
        wa_t = (self.wa.get("tests") or {}).get(tid) or {}
        pur = (self.wa.get("test_purpose") or {}).get(tid) or {}
        tp = (self.wa.get("test_plan") or {}).get(tid) or {}
        title = (self.ctx.get("titles") or {}).get(tid) or wa_t.get("title") or tp.get("test") or ""
        g = group_of(tid)
        gl = next((x[1] for x in GROUPS if x[0] == g), None)
        body = ["<dl>"]
        for lab, val in (("What it does", pur.get("what")), ("Why it is needed", pur.get("why")),
                         ("Pass", pur.get("pass")), ("Procedure", tp.get("procedure")),
                         ("Primary metrics", tp.get("metrics")), ("Tier", tp.get("tier")),
                         ("Method (harness)", (self.ctx.get("methods") or {}).get(tid))):
            if val:
                body.append("<dt>%s</dt><dd>%s</dd>" % (lab, self.md(val)))
        body.append("</dl>")
        units = self._units(tid)
        cur = [u for u in self.ctx.get("current") or [] if u.get("test") == tid]
        body.append("<h4>In this campaign</h4><dl>")
        plans = sorted({(self.ctx.get("plans") or {}).get(u.get("run")) or "?" for u in units})
        roles = sorted({(self.ctx.get("roles") or {}).get(u.get("run")) or "" for u in units} - {""})
        if units:
            body.append("<dt>Plans</dt><dd>%s</dd>" % escape(", ".join(plans)))
            if roles:
                body.append("<dt>Runs</dt><dd>%s</dd>" % self.text(escape("; ".join(roles))))
            params = next((u.get("params") for u in cur if u.get("params")), None)
            if params:
                body.append("<dt>Parameters as run</dt><dd><code>%s</code></dd>" % escape(json.dumps(
                    params, sort_keys=True, default=str)[:3000]))
            sec = any("not scored" in str((self.ctx.get("roles") or {}).get(u.get("run")) or "") for u in units)
            body.append("<dt>Scored</dt><dd>%s</dd>" % (
                "no: a secondary reading, not scored" if sec else
                "units with status done count; a unit that failed a blocking gate is invalid and not scored"))
        else:
            nr = next((x for x in (self.doc.get("tests") or {}).get("not_run") or [] if x.get("test") == tid), None)
            body.append("<dt>Ran</dt><dd>%s</dd>" % (self.text(escape("no: " + nr["reason"])) if nr else "no"))
        named = sorted(set(re.findall(r"\bD-\d{2}\b", " ".join(str(x) for x in (
            pur.get("pass"), pur.get("why"), pur.get("what"), tp.get("procedure"), tp.get("metrics"))))) & set(self.dec),
            key=_natural)
        if named:
            body.append("<dt>Decisions it names</dt><dd>%s</dd>" % ", ".join(self.trig(d) for d in named))
        body.append("</dl>")
        if units:
            body.append("<h4>Result per round and system</h4>" + self._test_results(tid, units))
        qs = wa_t.get("queries") or []
        if qs:
            body.append("<h4>Queries it runs</h4><p>%s</p>" % ", ".join(self.trig(q) for q in qs if q in self.keys))
        gates = sorted(set(re.findall(r"\bG-\d{2}\b", " ".join([str(pur.get("pass") or ""), str(
            wa_t.get("markdown") or "")]))) | {x for u in units for x in u.get("gates_failed") or []}, key=_natural)
        if gates:
            body.append("<h4>Gates applied</h4><p>%s</p>" % ", ".join(self.trig(x) for x in gates if x in self.keys))
        return self._wrap(tid, "%s: %s" % (escape(tid), escape(title)), "test%s" % (
            " in group " + self.trig("grp:" + g, gl) if gl else ""), "".join(body))

    def _test_results(self, tid, units):
        idx = self._unit_index()
        rd = {(x.get("unit")): x for x in (self.doc.get("tests") or {}).get("rederived_h30") or []}
        rows = []
        for u in sorted(units, key=lambda x: (x["round"], x["system"] != "os")):
            i = idx[(u["round"], u["test"], u["system"])]
            st = '<span class="xs-%s">%s</span>' % (escape(str(u["status"])), escape(str(u["status"])))
            if u.get("engine_status"):
                unit = "r%s-%s-%s" % (u["round"], tid, u["system"])
                x = rd.get(unit) or {}
                st += ' <span class="note">(re-derived: %s; run time: %s%s)</span>' % (
                    self.text(escape(str(u.get("rederived")))), escape(str(u["engine_status"])),
                    ("; label %s, run time %s" % (escape(str(x.get("label"))), escape(str(x.get("engine_label")))))
                    if x.get("label") else "")
            role = (self.ctx.get("roles") or {}).get(u["run"]) or ""
            rows.append("<tr><td>%s</td><td>%s</td><td>%s%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
                u["round"], NAME.get(u["system"], u["system"]), escape(u["run"]),
                (' <span class="note">%s</span>' % escape(role)) if role else "", st,
                self.text(escape(", ".join(u.get("gates_failed") or []))) or "-",
                self.readings(tid, u["system"], u["round"]) or "-"))
        merged = self.merged_readings(tid)
        return ("<table><tr><th>round</th><th>system</th><th>run</th><th>verdict</th><th>gates failed</th>"
                "<th>readings</th></tr>%s</table>%s" % ("".join(rows), merged))

    def _paths(self, tid, s, r):
        """The JSON paths of a (test, system, round) in tests.per_test, in the layout that test's table uses."""
        pt = (self.doc.get("tests") or {}).get("per_test") or {}
        base = "tests|per_test"
        t = pt.get(tid)
        sw = (pt.get("sweeps") or {}).get(tid)
        r = str(r)
        if sw and r in (sw.get(s) or {}):
            return "%s|sweeps|%s|%s|%s" % (base, tid, s, r)
        if isinstance(t, dict):
            if r in ((t.get(s) or {}).get("rounds") or {}):
                return "%s|%s|%s|rounds|%s" % (base, tid, s, r)
            if isinstance(t.get(s), dict) and r in t[s]:
                return "%s|%s|%s|%s" % (base, tid, s, r)
            if r in ((t.get("points") or {}).get(s) or {}):
                return "%s|%s|points|%s|%s" % (base, tid, s, r)
            if r in (t.get("rounds") or {}) and s in ("ch", "both"):
                return "%s|%s|rounds|%s" % (base, tid, r)
            if r in t and s == "both":
                return "%s|%s|%s" % (base, tid, r)
        return None

    def readings(self, tid, s, r) -> str:
        p = self._paths(tid, s, r)
        out = []
        if p:
            out += self._flat(p, jget(self.doc, p))
        pt = (self.doc.get("tests") or {}).get("per_test") or {}
        if tid == "TC-STO-01":
            for t in sorted(pt.get(tid) or {}):
                if t.startswith(s + "/") and str(r) in (pt[tid][t].get("rounds") or {}):
                    out += self._flat("tests|per_test|%s|%s|rounds|%s" % (tid, t, r), pt[tid][t]["rounds"][str(r)],
                                      prefix=t.split("/", 1)[1] + " ")
        if tid in ("TC-SER-01", "TC-SER-02", "TC-AA-01"):
            runs = self.doc.get("runs") or []
            k = next((i for i, x in enumerate(runs) if r in (x.get("rounds") or [])), None)
            if k is not None and tid == "TC-SER-01":
                out.append("round OS-OPT/CH geomean ratio %s [%s, %s]" % (
                    self.v("runs|%d|overall|geomean" % k), self.v("runs|%d|overall|lo" % k),
                    self.v("runs|%d|overall|hi" % k)))
            if isinstance(pt.get(tid), dict) and tid != "TC-AA-01":
                n = sum(1 for q, v in pt[tid].items() if isinstance(v, dict) and str(r) in ((v.get(s) or {}).get(
                    "rounds") or {}))
                out.append("%d queries; per query in each query's entry" % n)
        return "; ".join(out[:24]) + (" ..." if len(out) > 24 else "")

    def _flat(self, path, val, prefix="", depth=0):
        out = []
        if _isnum(val) or isinstance(val, (str, bool)) or val is None:
            if val is None:
                return out
            label = prefix.strip() or path.rsplit(SEP, 1)[-1]
            return ["%s %s" % (escape(label.replace("_", " ")), self.v(path) if _isnum(val) else escape(str(val)))]
        if isinstance(val, dict):
            for k2 in val:
                if k2 in ("steps",) or depth > 2:
                    continue
                if k2.startswith("engine_") and val.get(k2[7:]) == val[k2]:     # the run-time value, unchanged
                    continue
                out += self._flat(path + SEP + k2, val[k2], prefix + k2 + " ", depth + 1)
        elif isinstance(val, list):
            if len(val) <= 12 and all(_isnum(x) for x in val):
                out.append("%s %s" % (escape(prefix.strip().replace("_", " ")), ", ".join(
                    self.v(path + SEP + str(i)) for i in range(len(val)))))
            elif len(val) <= 8 and all(isinstance(x, list) and len(x) == 2 and all(_isnum(y) for y in x) for x in val):
                out.append("%s %s" % (escape(prefix.strip().replace("_", " ") or "points"), ", ".join(
                    "%s: %s" % (self.v(path + SEP + "%d|0" % i), self.v(path + SEP + "%d|1" % i))
                    for i in range(len(val)))))
            else:
                out.append("%s %d points (in the chart's plotted values)" % (
                    escape(prefix.strip().replace("_", " ") or "points"), len(val)))
        return out

    def merged_readings(self, tid) -> str:
        pt = (self.doc.get("tests") or {}).get("per_test") or {}
        out = []
        sw = (pt.get("sweeps") or {}).get(tid) or {}
        for s in ("os", "ch"):
            if "merged" in (sw.get(s) or {}):
                out.append("%s knee geomean %s req/s, spread %s" % (NAME[s], self.v(
                    "tests|per_test|sweeps|%s|%s|merged|geomean_knee_rps" % (tid, s)), self.v(
                    "tests|per_test|sweeps|%s|%s|merged|spread" % (tid, s))))
            t = (pt.get(tid) or {}).get(s) if isinstance(pt.get(tid), dict) else None
            if isinstance(t, dict):
                for k in ("geomean", "geomean_p50", "mean_rows_per_s", "spread"):
                    if _isnum(t.get(k)):
                        out.append("%s %s %s" % (NAME[s], k.replace("_", " "), self.v(
                            "tests|per_test|%s|%s|%s" % (tid, s, k))))
        return '<p class="note">Merged over rounds: %s.</p>' % "; ".join(out) if out else ""

    # ---- query
    def e_query(self, q):
        w = (self.wa.get("queries") or {}).get(q) or {}
        facts = dict(w.get("facts") or [])
        body = ["<dl>"]
        for lab in ("What it measures", "Persona / file", "Window", "Selectivity", "Parameters", "Answer rule",
                    "Translation", "Mixes", "Dashboards / alerts", "T0 tests", "Query sets"):
            if facts.get(lab):
                body.append("<dt>%s</dt><dd>%s</dd>" % (escape(lab), self.md(facts[lab])))
        uq = self.cat.queries.get(q) if self.cat else None
        uns = (uq.meta.get("unsupported") if uq else None) or {}
        if uns:
            body.append("<dt>Not timed</dt><dd>%s</dd>" % "; ".join("%s: %s" % (NAME.get(s, s), self.md(t))
                                                                      for s, t in sorted(uns.items())))
        for lim in w.get("limits") or []:
            body.append("<dt>Limit</dt><dd>%s</dd>" % self.md(lim))
        body.append("</dl>")
        tm = w.get("template") or {}
        body.append("<h4>Texts as stored in the catalog (both systems)</h4>")
        for k, lab in (("ppl", "OS-OPT, PPL"), ("opensearch_sql", "OS-OPT, OpenSearch SQL (reported, not scored)"),
                       ("clickhouse_sql", "ClickHouse SQL")):
            if tm.get(k):
                body.append('<p class="note">%s</p><pre data-t="template-%s">%s</pre>' % (
                    lab, k, escape(tm[k].rstrip("\n"))))
        mac = re.search(r"^Macros of the file used here: (.+)$", w.get("markdown") or "", re.M)
        if mac:
            body.append('<p class="note">%s</p>' % _md("Macros: " + mac.group(1)))
        rd = w.get("rendered") or {}
        cap = re.search(r"^\*\*Rendered\*\*, (.+?):", w.get("markdown") or "", re.M)
        body.append("<h4>Example: the texts sent, %s</h4>" % escape(cap.group(1) if cap else "round %s, literal set %s"
                                                                       % (rd.get("round"), rd.get("literal_set"))))
        lits = rd.get("literals") or {}
        body.append('<p class="note">Literals: %s</p>' % ", ".join("<code>%s=%s</code>" % (escape(a), escape(str(b)))
                                                                  for a, b in lits.items()))
        for k, lab in (("ppl", "PPL sent to OS-OPT"), ("opensearch_sql", "OpenSearch SQL sent to OS-OPT"),
                       ("clickhouse_sql", "ClickHouse SQL sent (database %s)" % rd.get("clickhouse_database"))):
            if rd.get(k):
                body.append('<p class="note">%s</p><pre data-t="rendered-%s">%s</pre>' % (escape(lab), k, escape(
                    rd[k])))
        body.append('<p class="note">How literals and windows rotate: %s. Each round and each iteration draws a '
                    'different element; both engines get the same sequence.</p>' % self.trig("rotation",
                                                                                            "the rotation rule"))
        lay = ((self.doc.get("ch_layout") or {}).get("labels") or {}).get(q)
        if lay:
            body.append('<p class="note">CH layout: %s (see %s).</p>' % (escape(lay), self.trig("D-88")))
        body.append(self._query_answers(q))
        body.append(self._query_latency(q))
        return self._wrap(q, "%s: %s" % (escape(q), escape(w.get("title") or "")), "query, %s" % (
            self.trig("suite:" + q[0], "suite " + q[0]) + (", persona " + escape(w.get("persona") or ""))), "".join(body))

    def _query_answers(self, q):
        rows = []
        for i, a in enumerate(self.doc.get("answers") or []):
            if a.get("qid") != q:
                continue
            rows.append("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td>"
                        "<td>%s</td></tr>" % (
                            escape(a["run"]), self.text(escape(a["unit"])) + (" (re-derived)" if a.get("rederived")
                                                                             else ""),
                            escape(str(a.get("outcome"))), escape(str(a.get("scored"))), self.v("answers|%d|sets" % i),
                            self.v("answers|%d|match" % i), self.v("answers|%d|approx" % i),
                            escape("; ".join(a.get("bad") or []) or "-")))
        if not rows:
            return ""
        return ("<h4>Answer check (%s, %s)</h4><table><tr><th>run</th><th>unit</th><th>outcome</th><th>scored</th>"
                "<th>sets</th><th>match</th><th>approx</th><th>mismatch / error</th></tr>%s</table>" % (
                    self.trig("TC-VAL-01"), self.trig("TC-VAL-02"), "".join(rows)))

    def _query_latency(self, q):
        pt = (self.doc.get("tests") or {}).get("per_test") or {}
        s1 = (pt.get("TC-SER-01") or {}).get(q) or {}
        s2 = (pt.get("TC-SER-02") or {}).get(q) or {}
        rows = []
        rounds = sorted({r for s in ("os", "ch") for r in ((s1.get(s) or {}).get("rounds") or {})} |
                        {r for s in ("os", "ch") for r in ((s2.get(s) or {}).get("rounds") or {})}, key=int)
        for r in rounds:
            for s in ("os", "ch"):
                b = "tests|per_test|TC-SER-01|%s|%s|rounds|%s" % (q, s, r)
                has1 = r in ((s1.get(s) or {}).get("rounds") or {})
                rows.append("<tr><td>%s</td><td>%s</td>%s<td>%s</td></tr>" % (
                    r, NAME[s], "".join("<td class=\"n\">%s</td>" % (self.v(b + SEP + k) if has1 else "-")
                                        for k in ("p50", "p90", "p99", "n", "errors")),
                    self.v("tests|per_test|TC-SER-02|%s|%s|rounds|%s" % (q, s, r))
                    if r in ((s2.get(s) or {}).get("rounds") or {}) else "-"))
        out = ""
        if rows:
            out += ("<h4>Latency per round and system (ms)</h4><table><tr><th>round</th><th>system</th><th>p50</th>"
                    "<th>p90</th><th>p99</th><th>n</th><th>errors</th><th>first run (%s)</th></tr>%s</table>" % (
                        self.trig("TC-SER-02"), "".join(rows)))
            out += '<p class="note">Hot latency from %s. Geomean p50 over rounds: %s.</p>' % (
                self.trig("TC-SER-01"), "; ".join("%s %s ms (spread %s)" % (
                    NAME[s], self.v("tests|per_test|TC-SER-01|%s|%s|geomean_p50" % (q, s)),
                    self.v("tests|per_test|TC-SER-01|%s|%s|spread_p50" % (q, s))) for s in ("os", "ch") if s in s1))
        mq = ((self.doc.get("merged") or {}).get("queries") or {}).get(q)
        if mq:
            out += ('<p class="note">OS-OPT/CH ratio of the hot medians: per round %s; geomean %s, spread %s (below '
                    '1: OS-OPT lower latency).</p>' % (", ".join(self.v("merged|queries|%s|per_stack|%d" % (q, i))
                                                                 for i in range(len(mq.get("per_stack") or []))),
                                                       self.v("merged|queries|%s|geomean" % q),
                                                       self.v("merged|queries|%s|spread" % q)))
        return out

    # ---- mix
    def e_mix(self, m):
        spec = self.mixes.get(m) or {}
        wts = spec.get("weights") or {}
        tot = sum(float(x) for x in wts.values()) or 1.0
        sent = set()
        users = []
        for tid, t in (self.wa.get("tests") or {}).items():
            ps = [c.get("params") or {} for c in t.get("conditions") or []]
            if any(p.get("mix") == m for p in ps):
                users.append(tid)
                sent |= set(t.get("queries") or [])
        rows = "".join("<tr><td>%s</td><td class=\"n\">%s</td><td class=\"n\">%.2f%%</td><td>%s</td></tr>" % (
            self.trig(q), escape(str(wv)), 100.0 * float(wv) / tot,
            "" if not users or q in sent else "not sent by the timed tests (marked unsupported in the catalog)")
            for q, wv in wts.items())
        slo = spec.get("slo") or {}
        body = ("<dl><dt>Persona</dt><dd>%s</dd><dt>Mix target</dt><dd>p99 &lt;= %s ms, errors &lt; %s</dd></dl>"
                "<h4>Composition</h4><table><tr><th>query</th><th>weight</th><th>share</th><th></th></tr>%s</table>"
                '<p class="note">Open-loop Poisson arrivals; each request draws its query by weight and its literals '
                'by the %s, the same sequence on both engines.</p>' % (
                    escape(str(spec.get("persona"))), escape(str(slo.get("p99_ms"))),
                    escape(str(slo.get("max_error_rate"))), rows, self.trig("rotation", "rotation rule")))
        if users:
            body += "<h4>Tests that use it</h4><p>%s</p>" % ", ".join(self.trig(t) for t in sorted(users, key=_natural))
        return self._wrap(m, "%s: query mix" % escape(m), "mix, %s" % self.trig("grp:mixes", "query mixes"), body)

    # ---- gate
    def e_gate(self, g):
        mean = (self.wa.get("gate_meaning") or {}).get(g)
        row = self.gates.get(g) or {}
        body = "<dl>%s%s%s</dl>" % (
            "<dt>Meaning</dt><dd>%s</dd>" % self.md(mean) if mean else "",
            "<dt>Threshold</dt><dd>%s</dd>" % self.md(row["threshold"]) if row.get("threshold") else "",
            "<dt>Evidence</dt><dd>%s</dd>" % self.md(row["evidence"]) if row.get("evidence") else "")
        failed = [u for u in self._units() if g in (u.get("gates_failed") or [])]
        body += ('<p class="note">In this campaign: %s.</p>' % (
            "current attempts that failed it: " + self.text(escape(", ".join(
                "r%s %s %s (%s)" % (u["round"], u["test"], NAME.get(u["system"], u["system"]), u["status"])
                for u in failed))) if failed else "no current attempt failed it"))
        return self._wrap(g, "%s: %s" % (escape(g), escape(row.get("name") or mean or "")), "validity gate", body)

    # ---- decision
    def e_decision(self, d):
        row = self.dec.get(d) or {}
        body = "<dl><dt>Date</dt><dd>%s</dd><dt>Decision</dt><dd>%s</dd><dt>Reason</dt><dd>%s</dd></dl>" % (
            escape(row.get("date") or ""), self.md(row.get("decision")), self.md(row.get("reason")))
        return self._wrap(d, escape(d), "decision (docs/decisions.md)", body)

    # ---- rule
    def e_rule(self, r):
        from .. import rederive_d77
        units = [x for x in (self.doc.get("tests") or {}).get("rederived_h30") or []
                 if "H-30" in (x.get("rules") or []) or not x.get("rules")]
        body = ("<dl><dt>Rule</dt><dd>%s</dd></dl><p class=\"note\">A verdict recorded at run time by an earlier rule "
                "is judged again offline from the saved steps; the run-time verdict stays beside it. %s</p>" % (
                    self.text(escape(rederive_d77.RULE)), ("Units re-derived by it here: " + self.text(escape(", ".join(
                        "%s %s -> %s" % (x["unit"], x.get("engine_status"), x.get("status")) for x in units))))
                    if units else "No unit of this report was re-derived by it."))
        return self._wrap(r, "%s: offline re-derivation of the D-77 verdict" % escape(r), "rule", body)

    # ---- rotation
    def e_rotation(self, key):
        rot = self.params.get("rotation") or {}
        wins = self.params.get("windows") or {}
        pools = self.params.get("pools") or {}
        body = ["<dl><dt>Rule</dt><dd>%s</dd>" % escape(str(rot.get("rule")))]
        if rot.get("first_run"):
            body.append("<dt>First run</dt><dd>%s</dd>" % self.text(escape(str(rot["first_run"]))))
        body.append("<dt>Both engines</dt><dd>%s</dd>" % ("the same sequence" if rot.get("same_sequence_both_engines")
                                                           else "-"))
        body.append("<dt>Dataset end</dt><dd><code>%s</code>; a window ends at the dataset end minus its rotated "
                    "offset (never now())</dd></dl>" % escape(str(self.params.get("dataset_end"))))
        body.append("<h4>Windows</h4><table><tr><th>window</th><th>length</th><th>offsets</th></tr>%s</table>" % "".join(
            "<tr><td>%s</td><td>%s</td><td>%s</td></tr>" % (escape(k), escape(str(v.get("length"))), escape(", ".join(
                str(x) for x in v.get("offsets") or []))) for k, v in wins.items()))
        body.append("<h4>Literal pools</h4><table><tr><th>parameter</th><th>size</th><th>note</th></tr>%s</table>" % "".join(
            "<tr><td>%s</td><td>%s</td><td>%s</td></tr>" % (escape(k), escape(str(v.get("size") or len(
                v.get("values") or []) or "-")), escape(str(v.get("note") or ""))) for k, v in pools.items()))
        return self._wrap(key, "Literal and window rotation", "query parameters (queries/catalog/params.yaml)",
                          "".join(body))


def _natural(k):
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", str(k))]
