# SPDX-License-Identifier: Apache-2.0
"""The combined summary page (D-406), part 4: chart keys, the header and the page itself."""
from __future__ import annotations

import base64
import datetime as dt
import json
import os

from . import sections as X
from . import settings as S
from . import storage as T
from .fmt import NUMW, cap1, e, frows_short, rhu, words_list
from .page import WL_DESC, Ctx, answer_block, pairs_of, same_config

ASSETS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
# model keys not embedded in the page: identities and the inputs of sections written here
DROP = ("hw", "unit_attempts", "serial_failures", "code_hash", "reasons", "s3", "stack", "parquet_t", "sto_ident",
        "os_settings", "n_os_settings_records", "started", "ended")
UNSCORED = {"W1": "a request-path reference", "W2": "the earlier texts of {first} to {last}, with a time window "
                                                    "that matched every row"}


def _sw(kind, color="", label=""):
    c = color
    svg = {
        "sq": '<svg width="12" height="12"><rect x="1" y="1" width="10" height="10" fill="%s"/></svg>' % c,
        "ci": '<svg width="12" height="12"><circle cx="6" cy="6" r="5" fill="%s"/></svg>' % c,
        "ring": '<svg width="12" height="12"><circle cx="6" cy="6" r="4.5" fill="none" stroke="%s" stroke-width="1.4"/>'
                '</svg>' % c,
        "diaf": '<svg width="12" height="12"><path d="M6 1l5 5-5 5-5-5z" fill="%s"/></svg>' % c,
        "sqo": '<svg width="12" height="12"><rect x="1.5" y="1.5" width="9" height="9" fill="var(--paper)" stroke="%s" '
               'stroke-width="1.4"/></svg>' % c,
        "diah": '<svg width="12" height="12"><path d="M6 1l5 5-5 5-5-5z" fill="var(--paper)" stroke="%s" '
                'stroke-width="1.3"/></svg>' % c,
        "rings": ''.join('<svg width="12" height="12"><circle cx="6" cy="6" r="4.5" fill="none" stroke="%s" '
                         'stroke-width="1.4"/></svg>' % x for x in ("var(--ch)", "var(--os)", "var(--nd)")),
        "line": '<svg width="24" height="12"><line x1="1" y1="6" x2="23" y2="6" stroke="%s" stroke-width="1.6"/></svg>' % c,
        "thin": '<svg width="24" height="12"><line x1="1" y1="6" x2="23" y2="6" stroke="var(--ink2)" stroke-opacity=".45" '
                'stroke-width="1.2"/></svg>',
        "bold": '<svg width="24" height="12"><line x1="1" y1="6" x2="23" y2="6" stroke="var(--ink)" stroke-width="2.6"/></svg>',
        "dash": '<svg width="24" height="12"><line x1="1" y1="6" x2="23" y2="6" stroke="%s" stroke-width="1.6" '
                'stroke-dasharray="4 3"/></svg>' % c,
        "tick": '<svg width="8" height="14"><line x1="4" y1="1" x2="4" y2="13" stroke="%s" stroke-width="2"/></svg>' % c,
        "bar": '<svg width="20" height="10"><rect x="0" y="2" width="20" height="7" fill="%s"/></svg>' % c,
        # the repeat-run whiskers: a horizontal and a vertical interval line, drawn as the marks' (.eb)
        "eb": '<svg width="16" height="16"><line x1="1" y1="8" x2="15" y2="8" stroke="var(--ink2)" stroke-opacity=".35" '
              'stroke-width="1"/><line x1="8" y1="1" x2="8" y2="15" stroke="var(--ink2)" stroke-opacity=".35" '
              'stroke-width="1"/></svg>',
        "baro": '<svg width="20" height="10"><rect x="0.6" y="2.6" width="18.8" height="5.8" fill="var(--paper)" '
                'stroke="var(--ink)" stroke-width="1.2"/></svg>',
        "cih": '<svg width="12" height="12"><circle cx="6" cy="6" r="3.8" fill="var(--paper)" stroke="%s" '
               'stroke-width="1.3"/></svg>' % c,
    }[kind]
    return "<span>%s%s</span>" % (svg, label)


def keys(C):
    OS, CH, ND = "var(--os)", "var(--ch)", "var(--nd)"
    verdict = (_sw("ci", CH, "ClickHouse faster") + _sw("ci", OS, "OpenSearch faster") +
               _sw("ci", ND, "no measurable difference"))
    sysm = _sw("ci", OS, "OpenSearch") + _sw("sq", CH, "ClickHouse")
    alt = [j for j in C.jobs if not C.dflt(j)]
    first_wl = C.wls[0]
    second = C.wls[1] if len(C.wls) > 1 else None
    # the p50/p90/p95/p99 marks on the lines: filled squares on the first workload's, hollow circles on the other's
    pct_rel = _sw("line", "var(--ink)", "one %s run" % first_wl) + \
        _sw("sq", "var(--ink)", "%s at p50, p90, p95 and p99" % first_wl) + \
        ((_sw("dash", "var(--ink2)", "one %s run" % second) +
          _sw("cih", "var(--ink2)", "%s at p50, p90, p95 and p99" % second)) if second else "")
    pct_first = _sw("diaf", "var(--ink)", "first execution, %s" % first_wl) + \
        (_sw("diah", "var(--ink2)", "first execution, %s" % second) if second else "")
    multi = [w for w in C.wls if len(C.W[w][0]["sto"]["os"]["targets"]) > 1]
    single = [w for w in C.wls if w not in multi]
    stot = "".join(_sw("ci", "var(--sel)", "%s logs" % w) + _sw("diaf", "var(--lgs)", "%s spans" % w) +
                   _sw("tick", "var(--ink)", "%s, both tables" % w) for w in multi[:1]) + \
        "".join(_sw("sqo", "var(--ink2)", "%s, container logs" % w) for w in single[:1])
    if alt:
        thin = "one query, runs at %s" % S.ref_plain(C.F)
        rings = _sw("rings", "", "%s (%s), one query, coloured by its verdict; not on the lines" % (
            " and ".join("%s %s" % (j["wl"], j["label"]) for j in alt) if len({j["wl"] for j in alt}) > 1 else
            "%s %s" % (alt[0]["wl"], " and ".join(j["label"] for j in alt)),
            "; ".join(sorted({C.F["tag"][(j["wl"], j["label"])] for j in alt}))))
    else:
        thin, rings = "one query", ""
    return dict(
        key_aa='<div class="key">%s%s%s<span class=v-rel>%s</span></div>' % (
            _sw("ci", OS, "OpenSearch, one query"), _sw("sq", CH, "ClickHouse, one query"),
            _sw("tick", "var(--ink)", "90th percentile of a system"), _sw("tick", "var(--bad)", "the run's noise limit")
            .replace("<span>", "", 1)[:-7]),
        key_rep='<div class="key">%s%s%s%s</div>' % (
            verdict.replace("ClickHouse faster", "same verdict on A and B: ClickHouse faster")
            .replace("OpenSearch faster", "same: OpenSearch faster").replace("no measurable difference",
                                                                            "same: no measurable difference"),
            _sw("ring", "var(--ink)", "different verdicts on A and B"), _sw("eb", "", "95% interval"),
            _sw("dash", "var(--ink2)", "A and B give the same result")),
        key_pct='<div class="key v-rel">%s%s</div><div class="key v-abs">%s%s</div>' % (
            pct_rel, pct_first, sysm,
            _sw("diaf", "var(--os)", "OpenSearch, first execution") + _sw("diaf", "var(--ch)", "ClickHouse, first execution")),
        key_sc='<div class="key">%s%s<span class=v-rel>%s</span><span class=v-abs>%s</span>%s</div>' % (
            verdict, _sw("thin", "", thin),
            _sw("bold", "", "overall result")[6:-7], _sw("bold", "", "typical query times, OpenSearch minus ClickHouse")
            [6:-7], rings),
        key_win='<div class="key v-abs">%s</div><div class="key v-rel">%s%s</div>' % (
            sysm, _sw("ci", CH, "ClickHouse's median lower"), _sw("ci", OS, "OpenSearch's median lower")),
        key_nc='<div class="key">%s</div>' % _sw("sq", CH, "one ClickHouse query"),
        key_stot='<div class="key">%s</div>' % stot,
        key_sto='<div class="key">%s%s%s</div>' % (_sw("bar", OS, "OpenSearch"), _sw("bar", CH, "ClickHouse"),
                                                  _sw("baro", "", "Parquet source files")),
        key_ing='<div class="key">%s%s</div>' % (_sw("bar", OS, "OpenSearch"), _sw("bar", CH, "ClickHouse")),
    )


MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December")


def dates_text(C):
    ds = sorted({d[:10] for j in C.jobs for d in (j.get("started"), j.get("ended")) if d and d[:4].isdigit()})
    if not ds:
        return "unknown dates"
    days = [dt.date.fromisoformat(d) for d in ds]
    a, b = days[0], days[-1]
    if a == b:
        return "%d %s %d" % (a.day, MONTHS[a.month - 1], a.year)
    if (a.year, a.month) == (b.year, b.month):
        return ("%d and %d %s %d" if (b - a).days == 1 else "%d to %d %s %d") % (a.day, b.day, MONTHS[a.month - 1],
                                                                                 a.year)
    return "%d %s to %d %s %d" % (a.day, MONTHS[a.month - 1], b.day, MONTHS[b.month - 1], b.year)


def scope_dl(C):
    out = []
    for wl in C.wls:
        js = C.W[wl]
        ts = list(js[0]["sto"]["os"]["targets"])
        ns = sorted({j["overall"]["n"] for j in js})
        nq = ("up to %d" % ns[-1]) if len(ns) > 1 else "%d" % ns[0]
        tiers = list(dict.fromkeys(j["tier"] for j in js))
        rows = {t: [j for j in js if j["tier"] == t][0]["rows"] for t in tiers}
        sizes = ["%s (%s%s)" % (t, frows_short(rows[t]), " rows" if i == 0 else "") for i, t in enumerate(tiers)]
        rep = [t for t in tiers if len([j for j in js if j["tier"] == t]) > 1]
        desc = cap1(WL_DESC.get(wl, wl))
        tbl = " in %s tables" % NUMW.get(len(ts), len(ts)) if len(ts) > 1 else ""
        s = "%s%s, %s scored queries. %s data size%s: %s." % (
            desc, tbl, nq, cap1(NUMW.get(len(tiers), str(len(tiers)))), "s" if len(tiers) > 1 else "",
            words_list(sizes))
        if rep:
            s += " %s each ran twice, on two separate stacks (runs A and B)." % words_list(rep) if all(
                len([j for j in js if j["tier"] == t]) == 2 for t in rep) else " %s ran more than once." % words_list(rep)
            if len(rep) < len(tiers):
                s += " %s ran once." % words_list([t for t in tiers if t not in rep])
        else:
            s += " Each size ran once."
        alt = [j for j in js if not C.dflt(j)]
        if alt:
            s += (" On the %s stack%s OpenSearch ran with %s; in every other run it was at %s (see "
                  "<a href=\"#settings\">OpenSearch settings</a>).") % (
                words_list([j["label"] for j in alt]), "s" if len(alt) > 1 else "",
                S.alt_with(C.F, (wl, alt[0]["label"])), S.ref_phrase(C.F).replace("OpenSearch's ", "the "))
        elif C.F["split"]:
            s += " All at %s." % S.ref_phrase(C.F).replace("OpenSearch's ", "the ")
        out.append("    <dt>Workload %s</dt><dd>%s</dd>" % (wl, s))
    return "\n".join(out)


def setup_dd(C, hw_os, price_os, hw_ch, price_ch):
    n = len(C.jobs)
    sets = ("some OpenSearch cluster settings differ" if C.F["diff"] else
            "the same tracked OpenSearch cluster settings in every run")
    return ('    <dt>Set-up</dt><dd>OpenSearch: %s, list price %s. ClickHouse: %s, list price %s. The same hardware and '
            'software in all %d runs; %s (see <a href="#settings">OpenSearch settings</a>).</dd>') % (
        hw_os, price_os, hw_ch, price_ch, n, sets)


def sc_blocks(C):
    out = []
    alt = [j for j in C.jobs if not C.dflt(j)]
    for wl in C.wls:
        out.append("  <h3>%s: how each query's gap changes with data size</h3>\n  <div class=\"chart\" id=\"c-sc-%s\">"
                   "</div>" % (wl, wl))
    if alt:
        through = " at %s (%s)" % (S.ref_plain(C.F, of=True), "; ".join(
            ("%s %s" % (wl, words_list([j["label"] for j in C.W[wl] if C.dflt(j)])))
            if any(not C.dflt(j) for j in C.W[wl]) else "every %s run" % wl for wl in C.wls))
        rings = " Rings: the same query in %s (%s), set just right of %s." % (
            " and ".join("%s %s" % (j["wl"], j["label"]) for j in alt) if len({j["wl"] for j in alt}) > 1 else
            "%s %s" % (alt[0]["wl"], " and ".join(j["label"] for j in alt)),
            "; ".join(sorted({C.F["tag"][(j["wl"], j["label"])] for j in alt})),
            words_list(list(dict.fromkeys(j["tier"] for j in alt))))
    else:
        through, rings = "", ""
    out.append('  <p class="cap v-rel">One line per query through its runs%s; the bold line is the overall result.%s '
               'Point at a line to pick it out. Log scale.</p>' % (through, rings))
    out.append('  <p class="cap v-abs">One line per query through its runs%s; the bold line is the difference between '
               'the typical query times, OpenSearch minus ClickHouse, as in the answer.%s Point at a line to pick it '
               'out. The scale makes 1, 10, 100 and 1,000 ms equally spaced.</p>' % (through, rings))
    return "\n".join(out)


def mx_blocks(C):
    sel = ('  <div class="ctrl"><label>Order <select class="sort"><option value="catalog">by query level</option>'
           '<option value="gap">largest gap first (last run)</option><option value="os">OpenSearch\'s best first (last '
           'run)</option></select></label></div>')
    return "\n".join("%s\n  <h3>%s: %s</h3>\n  <div class=\"mxw\" id=\"c-mx-%s\"></div>" % (sel, wl, WL_DESC.get(wl, wl),
                                                                                        wl) for wl in C.wls)


def unscored_dd(C):
    parts = []
    for wl in C.wls:
        uns = sorted({q for j in C.W[wl] for q, x in j["queries"].items() if x.get("unscored_reason")})
        if not uns:
            continue
        ids = uns[0] if len(uns) == 1 else "%s to %s" % (uns[0], uns[-1])
        d = UNSCORED.get(wl, "not scored").format(first=uns[0].rstrip("R"), last=uns[-1].rstrip("R"))
        parts.append("%s (%s) %s %s" % (ids, wl, "is" if len(uns) == 1 else "are", d))
    return ("; ".join(parts) + ". They are timed and shown, never scored.") if parts else ""


def testnames(C):
    wins = sorted({w for j in C.jobs for w in ((j["win"].get("os") or {}).get("windows") or [])},
                  key=lambda w: (w[-1] != "m", w[-1] != "h", int(w[:-1]) if w[:-1].isdigit() else 0))
    lim = sorted({(x["os"].get("over") or {}).get("limit_s") for j in C.jobs for x in j["queries"].values()
                  if (x["os"].get("over") or {}).get("limit_s")})
    unit = {"m": "minutes", "h": "hours", "d": "days"}
    wtxt = (" TC-WIN-01 time windows from %s %s to %s %s;" % (wins[0][:-1], unit.get(wins[0][-1], ""),
                                                               wins[-1][:-1], unit.get(wins[-1][-1], ""))) if wins else ""
    return ("TC-SER-01 hot latency (the headline); TC-SER-02 first execution with new parameter values; TC-SER-04 "
            "ClickHouse with its query condition cache off; TC-SER-06 queries that hit the 60 s limit, timed again "
            "with a %s s limit; TC-AA-01 each system against itself (two passes back to back);%s TC-CAL-02 fixed cost "
            "of a request; TC-ING-01 load; TC-STO-01 storage; TC-VAL-01 and TC-VAL-02 answer checks on both systems. A "
            "check named G-nn is a gate a unit must pass to count.") % (
        "/".join(str(x) for x in lim) or "300", wtxt)


def hwkey(j):
    h = j["hw"]
    return json.dumps([h["os"]["domain_config"].get(k) for k in ("data_nodes", "masters", "ebs", "engine_mode")] +
                      [[x.get("instance_type") for x in h["ch"]["hosts"]], h["ch"]["data"],
                       [x.get("instance_type") for x in h["clients"]], h["region"], h["az_id"], j["cost"],
                       j["serial_params"], j["versions"]["os_version_number"], j["versions"]["ch_versions"],
                       j["service_software"]], sort_keys=True)


def asset(name, mode="r"):
    with open(os.path.join(ASSETS, name), mode) as f:
        return f.read()


CHECK_MARK = "<!--COMBINED-CHECK-->"

# D-413: the third-party software the page inlines, with the licence file that must go with every copy of it
INLINED = [("d3 v7.9.0, ISC licence", "vendor/LICENSE-d3.txt"),
           ("IBM Plex Sans (the Plex font, weights 400 and 600), SIL Open Font License 1.1",
            "vendor/LICENSE-ibm-plex-sans.txt")]


def licences_html() -> str:
    """D-413: the licence texts of the inlined d3 script and Plex font, which both licences require in every copy."""
    texts = "\n\n".join("%s\n\n%s" % (name, asset(f).strip()) for name, f in INLINED)
    return ('<details id="licences"><summary>Third-party software in this page: d3 (ISC licence) and the IBM Plex Sans '
            'font (SIL Open Font License 1.1), with their licence texts</summary><pre>%s</pre></details>'
            % e(texts))


def files_text(C, files, earlier):
    """'428 files (3,690,000 bytes) from the counted attempt of each unit ... and 7 result.json files of earlier
    attempts of rerun units, used only for the rerun notes'."""
    N = C.N
    cnt = [k for k in files if k not in set(earlier)]
    cb = sum(files[k]["bytes"] for k in cnt)
    t = ("%s files (%s bytes) holding the manifest of each unit, the <code>requests.parquet</code> and <code>result.json</code> "
         "of the attempt it counts, and each run's own records") % (
        N("files|counted", len(cnt), "{:,}".format(len(cnt))), N("files|counted_bytes", cb, "{:,}".format(cb)))
    if earlier:
        names = sorted({k.rsplit("/", 1)[-1] for k in earlier})
        t += "; and %s %s files of earlier attempts of rerun units, used only for the rerun notes" % (
            N("files|earlier", len(earlier), "{:,}".format(len(earlier))),
            "<code>%s</code>" % names[0] if len(names) == 1 else "other")
    return t


def render(M, live=None, runs_uri="", built=None):
    """(html, numbers manifest, notes): the page from the model; the check note is the CHECK_MARK placeholder."""
    C = Ctx(M, live)
    notes = []
    if len({hwkey(j) for j in C.jobs}) != 1:
        raise ValueError("the runs do not have the same hardware, software and prices; the page states one set-up")
    j0 = C.jobs[0]
    hw = j0["hw"]
    dc = hw["os"]["domain_config"]
    sp = j0["serial_params"]
    K = keys(C)
    answers = "".join(answer_block(C, wl) for wl in C.wls)
    t_nc, t_fl = X.checks_block(C)
    erows, rrows = X.errors_block(C)
    files = M["raw_files"]
    built = built or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    font = {w: base64.b64encode(asset("vendor/plex-%d.woff2" % w, "rb")).decode() for w in (400, 600)}
    jm = [{k: v for k, v in j.items() if k not in DROP} for j in M["jobs"]]
    pairs = [{k: v for k, v in P.items() if k != "wl"} for P in M["pairs"]]
    model = json.dumps({"jobs": jm, "pairs": pairs, "consistency": M["consistency"], "catalog": M["catalog"]},
                       separators=(",", ":")).replace("</", "<\\/")
    big = X.quad_choice(C)[1]
    sets = {"%s|%s" % r: {"slices": int(C.F["per"][r]["s"].get("search.concurrent.max_slice_count", ("0",))[0])
                          if C.F["per"][r]["s"].get("search.concurrent.max_slice_count", ("x",))[0].isdigit() else None,
                          "dflt": C.F["dflt"][r], "tag": C.F["tag"][r]} for r in C.F["per"]}
    sets = json.dumps({"runs": sets, "pairs_wl": C.pairs_wl, "wls": C.wls, "main": "%s|%s" % (big["wl"], big["label"]),
                       "pairs_same": [same_config(C, w, P) for P, w in zip(M["pairs"], C.pairs_wl)]},
                      separators=(",", ":")).replace("</", "<\\/")
    srcs = "".join("<tr><td>%s</td><td><code>%s</code></td></tr>" % (e(i["file"]), i["sha256"]) for i in M["inputs"])
    rawlist = "".join("<tr><td><code>%s</code></td><td class=num>%s</td><td><code>%s</code></td></tr>" % (
        e(k), "{:,}".format(v["bytes"]), v["sha256"]) for k, v in sorted(files.items()))
    pl = (dc["data_nodes"]["count"], dc["data_nodes"]["instance_type"], dc["masters"]["count"],
          dc["masters"]["instance_type"], dc["ebs"]["gb"], dc["ebs"]["iops"], dc["ebs"]["throughput"])
    chh = hw["ch"]["hosts"]
    SB = T.storage_block(C, K)
    hw_os = "%d \u00d7 %s data nodes and %d \u00d7 %s dedicated masters, %d GB gp3 per data node (%d IOPS, %d MB/s)" % pl
    hw_ch = "%d \u00d7 %s, %d GB per node (%d IOPS, %d MB/s)" % (len(chh), chh[0]["instance_type"],
                                                               hw["ch"]["data"]["gb"], hw["ch"]["data"]["iops"],
                                                               hw["ch"]["data"]["throughput"])
    price_os = C.N("price|os", j0["cost"]["os"], "$%s/h" % rhu(j0["cost"]["os"], 2))
    price_ch = C.N("price|ch", j0["cost"]["ch"], "$%s/h" % rhu(j0["cost"]["ch"], 2))
    os_ver, ch_ver = j0["versions"]["os_version_number"], j0["versions"]["ch_versions"][0]
    title = "OpenSearch %s and ClickHouse %s: query latency in %d benchmark runs" % (os_ver, ch_ver, len(C.jobs))
    ncamp = len({j["campaign"] for j in C.jobs})
    scope = ("%s benchmark campaign%s run on %s in %s. Each run loads one dataset into both systems and times the "
             "same questions on both, one query at a time. Lower latency is better.") % (
        cap1(NUMW.get(ncamp, str(ncamp))), "s" if ncamp > 1 else "", dates_text(C),
        "%s (%s)" % (hw["region"], hw["az_id"]))
    changed_any = any(C.F["per"][r]["changed"] for r in C.F["per"])
    page = asset("template.html").format(
        title=e(title), title_h1=e(title), scope=scope,
        scope_dl=scope_dl(C) + "\n" + setup_dd(C, hw_os, price_os, hw_ch, price_ch),
        font400=font[400], font600=font[600], css=asset("page.css"), d3=asset("vendor/d3.min.js"),
        licences=licences_html(),
        app=asset("app.js"), model=model, sets=sets,
        settings=T.settings_block(C), storage=SB[0], storage2=SB[1], **K,
        os_ver=e(os_ver), os_sw=e(j0["service_software"]), ch_ver=e(ch_ver),
        clients="%d \u00d7 %s per stack" % (len(hw["clients"]), hw["clients"][0]["instance_type"]),
        sp="%d warm-up executions, then timed executions until %d are done or %d s have passed, with at least %d, "
           "a %d s time limit per execution, one query at a time per system, in shuffled order. In these runs %s" % (
               sp["warmup"], sp["max_iter"], sp["max_s"], sp["min_iter"], sp["timeout_s"], X.ncount(C)),
        answers=answers, mx_blocks=mx_blocks(C), mx_example=X.mx_example(C), rep_section=X.rep_section(C, K),
        sc_blocks=sc_blocks(C), win_head="Time range of the query (TC-WIN-01)",
        pct_lines=(" (solid %s, dashed %s)" % (C.wls[0], C.wls[1])) if len(C.wls) > 1 else "",
        quad_p=X.quadp(C), loadread=X.load_reading(C), tailsread=X.tails_reading(C), aan=X.aa_n(C),
        val2=X.val2note(C), nc=t_nc, floors=t_fl, loadrows=X.load_block(C),
        errrows=erows, rerunrows=rrows, nruns=len(C.jobs),
        settings_method=("OpenSearch cluster settings are the domains' own; the benchmark changes none (see "
                         "<a href=\"#settings\">OpenSearch settings</a>)." if not changed_any else
                         "A run records a change of an OpenSearch cluster setting (see <a href=\"#settings\">OpenSearch "
                         "settings</a>)."),
        testnames=testnames(C), unscored_dd=unscored_dd(C), runs_uri=e(runs_uri),
        crosscheck="No difference was found.",
        srcs=srcs, rawlist=rawlist, files_text=files_text(C, files, M.get("earlier_files") or []),
        built=built, verify=CHECK_MARK)
    return page, C.nb.kv, {"title": title, "notes": notes, "settings": {"diff": C.F["diff"], "split": C.F["split"],
                                                                        "alt": [list(r) for r in C.F["per"]
                                                                                if not C.F["dflt"][r]]}}
