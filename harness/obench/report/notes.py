# SPDX-License-Identifier: Apache-2.0
"""Add the D-93 readings to an already published campaign report as notes, keeping every published value.

    python -m obench.report.notes --report DIR --campaign RUN_DIR [...] [--post RUN_DIR ...] [--val RUN_DIR ...]

For a report built by earlier report code that the current code would not render with the same values: the readings
of obench.report.readings (second latency reading, empty answers, knees at 1, 2, 5 and 10 s, OS-OPT timeouts, qlogs
scope, whether ingest and storage compare the same targets) are computed from the same run folders and written
- to DIR/review-notes.json (the readings, with the command line and the run folders), and
- into DIR/index.html as a "Notes added on review" section before the first section, a "not comparable" callout
  beside the ingest and storage results when the two systems' scored targets differ, and the qlogs scope beside
  the qlogs results, and the open-loop window note (D-94) when the open-loop units cycled fixed windows.
DIR/campaign-report.json and every published number are left as they are. The previous index.html is kept as
DIR/index.pre-notes.html (the script refuses to run twice on the same report: it reads the kept copy if present, so
a rerun rebuilds the notes from the original page). Read-only on the run folders."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time

MARK = "<!--review-notes-->"


def _strip_markers(html: str) -> str:
    return re.sub(r"<!--x:[^=>]*=(.*?)-->", r"\1", re.sub(r"<!--x:([^=>]+?)-->", r"\1", html))


def build(report: str, mains: list, posts: list = (), vals: list = (), repeat_cache: dict | None = None) -> dict:
    from . import campaign_tests, readings_html as RH
    from .campaign import readings_doc
    from .explain import Explainer
    from ..catalog import REPO_ROOT
    rounds_dir = os.path.join(report, "rounds")     # round reports the campaign report built for run folders without one
    units = []
    for p in list(mains) + list(posts) + list(vals):
        r = campaign_tests.read_run(p, rounds_dir)
        units += [dict(u, run=r["id"]) for u in r["units"].values()]
    # current unit per (stack, test, system): the later run in the order given wins, as the report's own rule
    cur = {}
    for u in units:
        stack = next((os.path.basename(m.rstrip("/")) for m in mains if u["run"].startswith(
            os.path.basename(m.rstrip("/")))), u["run"])
        cur[(stack, u["test"], u["system"])] = u
    rd = readings_doc(mains, list(vals), list(cur.values()), repeat_cache, built_dir=rounds_dir)
    doc = {"readings": rd}
    ex = Explainer(REPO_ROOT, json.loads(json.dumps(doc, default=str)), {})
    parts = []
    for f in (RH.caveats,):
        c = f(ex)
        if c:
            parts.append('<div class="callout" role="note">%s</div>' % "".join(c))
    parts += ['<div id="readings"></div>' + RH.headline_section(ex), RH.empty_section(ex),
              '<div id="knees"></div>' + RH.knee_section(ex), RH.window_note(ex), RH.timeout_note(ex),
              RH.qscope_note(ex), RH.not_comparable(ex, "TC-ING-01"), RH.not_comparable(ex, "TC-STO-01")]
    sec = ('%s<h2 id="review-notes">Notes added on review (D-93)</h2><p class="note">Added %s from the same run folders '
           'with <code>python -m obench.report.notes</code>; every number published below is unchanged. These readings '
           'are computed from the archived records by the current report code.</p>%s%s' % (
               MARK, time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()), "".join(p for p in parts if p), MARK))
    return {"section": _strip_markers(sec), "doc": rd, "qscope": _strip_markers(RH.qscope_note(ex)),
            "nc": {t: _strip_markers(RH.not_comparable(ex, t)) for t in ("TC-ING-01", "TC-STO-01")},
            "wshift": _strip_markers(RH.window_note(ex, anchor=False))}


def apply(report: str, notes: dict) -> str:
    """The page with the notes inserted (from the kept original)."""
    keep = os.path.join(report, "index.pre-notes.html")
    page = os.path.join(report, "index.html")
    if not os.path.exists(keep):
        shutil.copyfile(page, keep)
    html = open(keep, encoding="utf-8").read()
    i = html.find("<h2 ")
    html = html[:i] + notes["section"] + html[i:] if i >= 0 else html + notes["section"]
    # qlogs scope beside the qlogs results: the across-rounds and per-query sections and the M-Q throughput
    if notes["qscope"]:
        for a in ("across", "queries", "throughput"):
            m = re.search(r'<h2 id="%s">[^<]*</h2>' % a, html)
            if m:
                html = html[:m.end()] + notes["qscope"] + html[m.end():]
    # the open-loop window note beside the TC-CON-04 knees (D-94): the throughput section and the TC-CON-04 test entry
    if notes.get("wshift"):
        m = re.search(r'<h2 id="throughput">[^<]*</h2>', html)
        if m:
            html = html[:m.end()] + notes["wshift"] + html[m.end():]
        j = html.find('<h4 class="tst" id="test-TC-CON-04">')
        if j >= 0:
            k = html.find("</h4>", j) + len("</h4>")
            html = html[:k] + notes["wshift"] + html[k:]
    for tid, nc in notes["nc"].items():
        if not nc:
            continue
        head = '<h4 class="tst" id="test-%s">' % tid
        j = html.find(head)
        if j >= 0:
            k = html.find("</h4>", j) + len("</h4>")
            html = html[:k] + nc + html[k:]
        if tid == "TC-ING-01":
            for h3 in ("<h3>Ingest</h3>",):
                html = html.replace(h3, h3 + nc, 1)
    return html


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m obench.report.notes", description=__doc__.split("\n\n")[0])
    ap.add_argument("--report", required=True)
    ap.add_argument("--campaign", nargs="+", required=True)
    ap.add_argument("--post", nargs="*", default=[])
    ap.add_argument("--val", nargs="*", default=[])
    ap.add_argument("--repeat-cache-pct", type=float, default=None,
                    help="share of repeated serial texts ClickHouse's query condition cache served (from its query log)")
    ap.add_argument("--repeat-cache-source", default=None, help="where that share was measured (default: this campaign)")
    a = ap.parse_args(argv)
    for d in a.campaign + a.post + a.val:
        if os.path.abspath(a.report).startswith(os.path.abspath(d).rstrip("/") + "/"):
            sys.exit("refusing to write inside a run folder: %s" % a.report)
    rc = {"pct": a.repeat_cache_pct, "source": a.repeat_cache_source} if a.repeat_cache_pct is not None else None
    n = build(a.report, a.campaign, a.post, a.val, rc)
    html = apply(a.report, n)
    tmp = os.path.join(a.report, "index.html.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(html)
    os.replace(tmp, os.path.join(a.report, "index.html"))
    with open(os.path.join(a.report, "review-notes.json"), "w", encoding="utf-8") as f:
        json.dump({"command": sys.argv, "campaign": a.campaign, "post": a.post, "val": a.val,
                   "built": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "readings": n["doc"]}, f, indent=1,
                  default=str)
    print(json.dumps({"report": a.report, "bytes": len(html.encode()), "qscope": bool(n["qscope"]),
                      "not_comparable": [t for t, v in n["nc"].items() if v]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
