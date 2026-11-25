# SPDX-License-Identifier: Apache-2.0
"""D-325: the Improved-vs-original comparison across two stacks of identical spec, with the stack-to-stack spread
beside every ratio (full and concise views).

The two OpenSearch layouts run on different domains of the same spec (SA/MA: the current layout; SB/MB: the
Improved layout), so a ratio of their medians mixes the layout's effect with the domains' own difference. Two
measures of that difference sit beside every ratio:

  - ClickHouse spread: the same ClickHouse schema, data and query texts on both stacks' own ClickHouse nodes, so the
    ratio of ClickHouse's hot medians (stack B / stack A) per query is the stack-to-stack spread of hardware of that
    spec, measured in the same jobs (tiers S and M);
  - OpenSearch A/A (tier S): stack B runs the current layout's TC-SER-01 on its own current-layout load before its
    Improved load, so the ratio of that reading to stack A's is the OpenSearch domain-to-domain spread itself.

A layout ratio is called a layout effect only when it lies outside [1/s, s] for the larger of the two spreads s of
that query (outside the spread); otherwise "within the spread".

    python -m obench.report.stackspread --orig <A report> --imp <B report> [--aa <B A/A report>] --out <dir>
"""
from __future__ import annotations

import json
import os
from html import escape

from .compare import _qrows, geo, load, qkey
from .html import table


def _r(a, b):
    return a / b if isinstance(a, (int, float)) and isinstance(b, (int, float)) and a > 0 and b > 0 else None


def _band(x):
    return max(x, 1 / x) if x else None


def rows(orig: dict, imp: dict, aa: dict | None = None) -> list:
    """Per query: OpenSearch on A (original) and B (Improved), their ratio, ClickHouse on A and B and their ratio,
    the OpenSearch A/A ratio (B current / A current) when given, and the verdict."""
    qa, qb = _qrows(orig), _qrows(imp)
    qaa = _qrows(aa) if aa else {}
    out = []
    for q in sorted(set(qa) & set(qb), key=qkey):
        a, b = qa[q], qb[q]
        r = _r(b.get("os_ms"), a.get("os_ms"))
        chr_ = _r(b.get("ch_ms"), a.get("ch_ms"))
        osaa = _r((qaa.get(q) or {}).get("os_ms"), a.get("os_ms")) if aa else None
        s = max([x for x in (_band(chr_), _band(osaa)) if x] or [None]) if (chr_ or osaa) else None
        verdict = None
        if r and s:
            verdict = "outside the spread" if (r > s or r < 1 / s) else "within the spread"
        out.append({"q": q, "os_a": a.get("os_ms"), "os_b": b.get("os_ms"), "ratio": r, "ch_a": a.get("ch_ms"),
                    "ch_b": b.get("ch_ms"), "ch_spread": chr_, "os_aa": osaa, "spread": s, "verdict": verdict})
    return out


def summary(rs: list) -> dict:
    g = geo([x["ratio"] for x in rs])
    gc = geo([x["ch_spread"] for x in rs])
    ga = geo([x["os_aa"] for x in rs])
    return {"n": len(rs), "geomean_ratio": g, "geomean_ch_spread": gc, "geomean_os_aa": ga,
            "outside": sum(1 for x in rs if x["verdict"] == "outside the spread"),
            "within": sum(1 for x in rs if x["verdict"] == "within the spread")}


def _f(x, d=3):
    return "n/a" if x is None else ("%.*f" % (d, x))


NOTE = ("The two layouts ran on two stacks of identical spec. Beside each Improved / original ratio: the ClickHouse "
        "spread (the same ClickHouse schema, data and texts on both stacks: B / A) and, at tier S, the OpenSearch A/A "
        "spread (stack B's current-layout reading before its Improved load / stack A's). A ratio outside the larger "
        "spread is marked as a layout effect; a ratio within it cannot be told apart from the stacks' own difference.")


def html(rs: list, concise: bool = False) -> str:
    s = summary(rs)
    head = ('<p class="note"><b>Stack-to-stack spread (D-325).</b> %s</p><p class="note">Geomean Improved / original '
            '%s over %d queries; ClickHouse spread geomean %s%s; %d queries outside the spread, %d within.</p>' % (
                escape(NOTE), _f(s["geomean_ratio"]), s["n"], _f(s["geomean_ch_spread"]),
                "; OpenSearch A/A geomean %s" % _f(s["geomean_os_aa"]) if s["geomean_os_aa"] else "",
                s["outside"], s["within"]))
    if concise:
        body = [[escape(x["q"]), _f(x["ratio"]), _f(x["ch_spread"]), _f(x["os_aa"]), escape(x["verdict"] or "n/a")]
                for x in rs]
        return head + '<div style="overflow-x:auto">%s</div>' % table(
            ["query", "Improved / original (OS)", "ClickHouse spread B/A", "OS A/A B/A", "verdict"], body)
    body = [[escape(x["q"]), _f(x["os_a"], 1), _f(x["os_b"], 1), _f(x["ratio"]), _f(x["ch_a"], 1), _f(x["ch_b"], 1),
             _f(x["ch_spread"]), _f(x["os_aa"]), escape(x["verdict"] or "n/a")] for x in rs]
    return head + '<div style="overflow-x:auto">%s</div>' % table(
        ["query", "OS A original ms", "OS B Improved ms", "Improved / original", "CH A ms", "CH B ms",
         "ClickHouse spread B/A", "OS A/A B/A", "verdict"], body)


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="obench.report.stackspread", description=__doc__.split("\n\n")[0])
    ap.add_argument("--orig", required=True)
    ap.add_argument("--imp", required=True)
    ap.add_argument("--aa")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    rs = rows(load(a.orig), load(a.imp), load(a.aa) if a.aa else None)
    os.makedirs(a.out, exist_ok=True)
    for name, conc in (("index.html", False), ("concise.html", True)):
        with open(os.path.join(a.out, name), "w", encoding="utf-8") as f:
            f.write("<!doctype html><meta charset=utf-8><title>Stack spread</title>" + html(rs, conc))
    with open(os.path.join(a.out, "stackspread.json"), "w", encoding="utf-8") as f:
        json.dump({"rows": rs, "summary": summary(rs)}, f, indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
