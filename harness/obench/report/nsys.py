# SPDX-License-Identifier: Apache-2.0
"""D-453: the systems of a multi-system round report (threesys.py) and how the pages show each one.

The pages (threesys_page.py, threesys_detail.py) read module tables (names, markers, colours, views, lanes). They are
set from the model by `tables` before a page is written, so a stack of two jobs (three systems) gets exactly the
tables of the three-system report and a stack of more jobs one more system per job.

Each system has one colour (Okabe-Ito and Tol's colour-blind-safe sets), one marker shape and its name everywhere,
so the colour is never the only signal; seven OpenSearch systems are distinguishable by shape alone. Every
ClickHouse control (job k's ClickHouse) is drawn as ClickHouse with a hollow square and named by its job.
"""
from __future__ import annotations

import math

# marker per OpenSearch system in job order: circle, triangle, diamond, down triangle, cross, star, hexagon
SHAPES = ("circle", "tri", "diamond", "dtri", "cross", "star", "hex")
TEXT_MARK = {"square": "\u25a0", "hsquare": "\u25a1", "circle": "\u25cf", "tri": "\u25b2", "diamond": "\u25c6",
             "dtri": "\u25bc", "cross": "\u271a", "star": "\u2605", "hex": "\u2b22"}
# colour per OpenSearch system from job 3 on (light, dark): bluish green, ochre, black/grey, wine, steel blue
COLOURS = (("#009E73", "#2BC59A"), ("#8C6D00", "#F0E442"), ("#333333", "#D9D9D9"), ("#882255", "#CC6677"),
           ("#3A7CA5", "#9ECAE1"))
DASH = ("", "5 3", "1.5 2.5", "7 2 1.5 2", "3 3", "8 3", "2 4")


def cls_of(k: str) -> str:
    """The CSS class suffix of a system: ch for every ClickHouse, opt, gen, s<k> for job k's OpenSearch system."""
    if k == "ch" or (k.startswith("ch") and k[2:].isdigit()):
        return "ch"
    if k in ("opt", "gen"):
        return k
    return "s" + k[2:]


def tables(M: dict) -> dict:
    """Every table the pages read, from the model (a model without `systems` is a stack of two jobs)."""
    from .threesys import LONG, NAME, SHORT, layout, os_key
    n = len(M.get("runs") or {}) or 2
    L = M.get("systems") or layout(n)
    nm = M.get("names") or {}
    T = {"N": n, "SYS": tuple(L["sys"]), "SYS4": tuple(L["sys4"]), "OS": tuple(L["os"]), "CTL": tuple(L["ctl"]),
         "JOB": dict(L["job"]), "DOCSYS": dict(L["docsys"]), "CH_OF": dict(L["ch_of"]),
         "NAME": {k: (nm.get(k) or {}).get("name") or NAME[k] for k in L["sys4"]},
         "SHORT": {k: (nm.get(k) or {}).get("short") or SHORT[k] for k in L["sys4"]},
         "LONG": {k: (nm.get(k) or {}).get("long") or LONG[k] for k in L["sys4"]}}
    pk = ["%s_%s" % tuple(p) for p in L["pairs"]]
    T["PKEYS"] = tuple(pk)
    T["PAIR_OF"] = {k: tuple(p) for k, p in zip(pk, L["pairs"])}
    T["SIDES"] = {k: (a, L["ch_of"][a] if b == "ch" else b) for k, (a, b) in zip(pk, L["pairs"])}
    T["CLS"] = {k: cls_of(k) for k in L["sys4"]}
    shp = {"ch": "square"}
    shp.update({c: "hsquare" for c in L["ctl"]})
    shp.update({k: SHAPES[i % len(SHAPES)] for i, k in enumerate(L["os"])})
    T["SHAPE"] = shp
    T["MARK"] = {k: TEXT_MARK[shp[k]] for k in L["sys4"]}
    T["GROUPS"] = {j: (M.get("groups") or {}).get(os_key(j)) for j in range(1, n + 1)}
    T["ALL"] = {2: "all three", 3: "all four", 4: "all five", 5: "all six", 6: "all seven"}.get(
        n, "all %d" % (n + 1))
    T["VIEWS"] = (("all", T["ALL"][0].upper() + T["ALL"][1:]),) + tuple(
        (k, "%s vs %s" % (T["SHORT"][a], T["SHORT"][b])) for k, (a, b) in T["PAIR_OF"].items())
    T["VIEW_SYS"] = dict({"all": T["SYS"]}, **{k: v for k, v in T["SIDES"].items()})
    return T


def css(T: dict) -> str:
    """The styles of the systems from job 3 on and of a view selector of more than four views (nothing for a stack of
    two jobs, whose pages keep the three-system report's styles)."""
    if T["N"] <= 2:
        return ""
    out, light, dark = [], [], []
    for i, k in enumerate(T["OS"][2:]):
        c = T["CLS"][k]
        lc, dc = COLOURS[i % len(COLOURS)]
        light.append("--%s:%s" % (c, lc))
        dark.append("--%s:%s" % (c, dc))
        d = DASH[(i + 2) % len(DASH)]
        out.append(".c-%s{color:var(--%s)}svg .m-%s,svg .b-%s,svg .bx-%s{fill:var(--%s)}svg .ln-%s{stroke:var(--%s);"
                   "fill:none;stroke-width:1.8%s}svg .rb-%s,svg .tk-%s,svg .cz-%s,svg .ca-%s{stroke:var(--%s)}" % (
                       c, c, c, c, c, c, c, c, (";stroke-dasharray:%s" % d) if d else "", c, c, c, c, c))
    nv = len(T["VIEWS"])
    sel = ",".join(".tabs>input:nth-of-type(%d):checked~div.panel:nth-of-type(%d)" % (i, i) for i in range(5, nv + 1))
    return "\n:root{%s}\n@media (prefers-color-scheme: dark){:root{%s}}\n%s\n%s\n" % (
        ";".join(light), ";".join(dark), "".join(out), (sel + "{display:block}") if sel else "")


def shape_svg(kind: str, c: str, xx: float, y: float, r: float, extra: str = "") -> str:
    """One marker of shape `kind` (class `c`) centred on (xx, y) with radius about r."""
    if kind in ("square", "hsquare"):
        return '<rect class="%s" x="%.1f" y="%.1f" width="%.1f" height="%.1f"%s/>' % (
            c, xx - r * .87, y - r * .87, r * 1.74, r * 1.74, extra)
    if kind == "circle":
        return '<circle class="%s" cx="%.1f" cy="%.1f" r="%.1f"%s/>' % (c, xx, y, r, extra)
    if kind == "tri":
        return '<path class="%s" d="M%.1f %.1f L%.1f %.1f L%.1f %.1f Z"%s/>' % (
            c, xx, y - r * 1.13, xx + r * 1.09, y + r * .87, xx - r * 1.09, y + r * .87, extra)
    if kind == "dtri":
        return '<path class="%s" d="M%.1f %.1f L%.1f %.1f L%.1f %.1f Z"%s/>' % (
            c, xx, y + r * 1.13, xx + r * 1.09, y - r * .87, xx - r * 1.09, y - r * .87, extra)
    if kind == "diamond":
        return '<path class="%s" d="M%.1f %.1f L%.1f %.1f L%.1f %.1f L%.1f %.1f Z"%s/>' % (
            c, xx, y - r * 1.2, xx + r * 1.0, y, xx, y + r * 1.2, xx - r * 1.0, y, extra)
    if kind == "cross":
        a, b = r * 1.1, r * .38
        return ('<path class="%s" d="M%.1f %.1fH%.1fV%.1fH%.1fV%.1fH%.1fV%.1fH%.1fV%.1fH%.1fV%.1fH%.1fZ"%s/>' % (
            c, xx - b, y - a, xx + b, y - b, xx + a, y + b, xx + b, y + a, xx - b, y + b, xx - a, y - b, xx - b,
            extra))
    if kind == "star":
        pts = []
        for i in range(10):
            rr = r * 1.2 if i % 2 == 0 else r * .5
            t = -math.pi / 2 + i * math.pi / 5
            pts.append("%.1f %.1f" % (xx + rr * math.cos(t), y + rr * math.sin(t)))
        return '<path class="%s" d="M%sZ"%s/>' % (c, " L".join(pts), extra)
    pts = ["%.1f %.1f" % (xx + r * math.cos(math.pi / 6 + i * math.pi / 3),
                          y + r * math.sin(math.pi / 6 + i * math.pi / 3)) for i in range(6)]
    return '<path class="%s" d="M%sZ"%s/>' % (c, " L".join(pts), extra)
