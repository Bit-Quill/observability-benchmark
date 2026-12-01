# SPDX-License-Identifier: Apache-2.0
"""D-189: one concise comparison of several campaigns (OpenSearch versions and flavours), from their
campaign-report.json files.

    obench report --compare <campaign-report.json or report dir>... --out <dir>

writes <dir>/compare.html (self-contained: the comparison view of D-197, drawn by mission-control/src/compare-view.js,
the renderer Mission Control's Compare view uses too, inlined with its stylesheet and the model) and
<dir>/compare.json (every number of the page). Mission Control's Compare view (mission-control/src/compare.ts)
computes the same numbers from the same published files; tests/fixtures/compare/ holds the shared fixtures and the expected compare.json that both sides are
tested against.

Runs are grouped by dataset tier. Per tier, with the campaigns in the order given (the first is the reference):

- the common set: the queries every compared campaign of the tier scored (each campaign's own common set, D-114,
  intersected), less the queries whose ClickHouse text a timed revision changed where the campaigns sent different
  texts of them (D-293: Q30, Q32; D-346: Q2, Q4, Q6, Q27, Q28; their rows are marked "ClickHouse text differs
  (D-...)" and a warning names the texts);
- per campaign: its flavour (OS version, ours or external, dedicated cluster managers or not, region and AZ IDs, from
  the identity block D-188, else the hardware record), code tree and plan, the headline OS/CH geometric mean over the
  common set with a 95% CI and over its own set (its published headline);
- flavour ratios over the common set, overall, per level and per use case: the geometric mean of OpenSearch's hot
  medians of campaign X over that of campaign Y ("OpenSearch X / OpenSearch Y"), and the same normalised by each
  campaign's own ClickHouse, the ratio of their OS/CH ratios;
- per query: each campaign's OpenSearch and ClickHouse hot medians and OS/CH ratio, ClickHouse's spread across the
  campaigns (ClickHouse is each stack's control, so its spread is the stack and region noise), and the ratios;
- first-run headline (TC-SER-02), load rate per system (TC-ING-01), the driver floors (TC-CAL-01, TC-CAL-02), the
  queries each campaign left out with the reason, and each round's identity block;
- warnings: dataset manifests that differ within a tier, campaigns on different code trees or plans, and campaigns
  whose reports lack a field the comparison needs.

CI of a headline over a query set: the per-query bootstrap replicates are not in campaign-report.json, so the CI uses
each round's standard deviation of the log of every query's bootstrap ratios (`per_stack_log_sd`, D-189) and the
normal approximation: the log headline is the mean over the rounds of the mean over the queries of the log ratios,
whose variance is the sum of the per-query variances over (rounds x queries) squared (the queries and rounds are
bootstrapped independently). A report built before D-189 has no such field: its CI is shown as not available.

Every number comes from the files; no host name, instance id or address is read into the page except the identity
block's endpoint and domain ARN, as the concise view shows them (D-188).
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
from html import escape

Z95 = 1.959963984540054
FILE_HTML, FILE_JSON = "compare.html", "compare.json"
VERSION = 2


# ------------------------------------------------------------------ helpers (mirrored in mission-control/src/compare.ts)

def qkey(q: str):
    m = re.match(r"^([A-Z]+)(\d+)$", q)
    return (m.group(1), int(m.group(2))) if m else (q, 0)


def geo(vals):
    v = [x for x in vals if isinstance(x, (int, float)) and x > 0]
    return math.exp(sum(math.log(x) for x in v) / len(v)) if v else None


def ratio(a, b):
    return a / b if a and b else None


def spread(vals):
    v = [x for x in vals if isinstance(x, (int, float)) and x > 0]
    return max(v) / min(v) if len(v) > 1 else None


def load(path: str) -> dict:
    """A campaign-report.json, given as the file or the report directory that holds it."""
    p = os.path.join(path, "campaign-report.json") if os.path.isdir(path) else path
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def campaign_name(doc: dict, fallback: str = "") -> str:
    for r in doc.get("runs") or []:
        n = (r.get("record") or {}).get("name")
        if n:
            return str(n)
    return fallback or "campaign"


def tier_of(doc: dict) -> str:
    ds = sorted(((doc.get("systems") or {}).get("datasets") or {}))
    return "+".join(ds) if ds else "unknown"


def _masters_yes(text) -> bool | None:
    if text is None:
        return None
    t = str(text).strip().lower()
    return not (t.startswith("none") or t.startswith("no ") or t in ("", "no", "0"))


def flavour(doc: dict) -> dict:
    """The flavour of a campaign's OpenSearch: version, ours or external, dedicated cluster managers, region and AZ
    IDs, from the identity blocks of its rounds (D-188), else from its hardware and versions records."""
    sysd = doc.get("systems") or {}
    ids, hw, vers = sysd.get("os_identity") or {}, sysd.get("hardware") or {}, sysd.get("versions") or {}
    runs = [r.get("run_id") for r in doc.get("runs") or []]
    osv, ext, mgr, reg, az, src = [], [], [], [], [], []
    for rid in runs:
        i, h, v = ids.get(rid) or {}, hw.get(rid) or {}, vers.get(rid) or {}
        osv.append(i.get("os_version") or v.get("os_version_number"))
        e = i.get("external")
        if e is None:
            e = str(h.get("topology") or "").endswith("-extos") or bool((h.get("os") or {}).get("external"))
        ext.append(bool(e))
        m = _masters_yes(i.get("masters")) if i else None
        if m is None:
            m = bool(((h.get("os") or {}).get("masters") or {}).get("count"))
        mgr.append(m)
        reg.append(i.get("region") or h.get("region"))
        az.append(i.get("az_id") or h.get("az_id"))
        src.append("identity block" if i else "hardware record")
    one = lambda xs: sorted({str(x) for x in xs if x is not None})
    f = {"os_version": ", ".join(one(osv)) or "n/a", "external": any(ext), "dedicated_managers": all(mgr) if mgr else None,
         "mixed": len(set(ext)) > 1 or len(set(mgr)) > 1, "region": ", ".join(one(reg)) or "n/a",
         "az_ids": one(az), "source": ", ".join(one(src)) or "n/a"}
    lay = sorted({(r or {}).get("layout") or "single" for r in (sysd.get("os_logs_layout") or {}).values()})
    if lay:                                     # D-299: only a campaign that records its logs layout
        f["logs_layout"] = ", ".join(lay)
    from .osengine import doc_mode
    if doc_mode(doc) == "GENERAL":              # D-417: only a campaign on a general-engine domain
        f["engine"] = "general"
    f["label"] = flavour_label(f)
    return f


def flavour_label(f: dict) -> str:
    return "OS %s%s, %s, %s; %s %s%s" % (
        f["os_version"], " general engine" if f.get("engine") == "general" else "",                         # D-417
        "external domain" if f["external"] else "our domain",
        "dedicated cluster managers" if f["dedicated_managers"] else "no dedicated cluster managers",
        f["region"], "/".join(f["az_ids"]) or "n/a",
        "; logs: %s" % ("one index per day" if f["logs_layout"] == "daily" else
                        "single index" if f["logs_layout"] == "single" else
                        "one ch-exact index" if f["logs_layout"] == "ch-exact" else
                        "one ch-exact index, no pipeline" if f["logs_layout"] == "ch-exact-np" else
                        "one ch-exact index, every field indexed" if f["logs_layout"] == "ch-exact-gen" else
                        f["logs_layout"])
        if f.get("logs_layout") else "")


# ------------------------------------------------------------------ reasons (mirrored in compare.ts)

NAME = {"os": "OS-OPT", "ch": "CH"}


def _name(system) -> str:
    """NAME of a system; the OpenSearch system's is that of the campaign being read (D-417: OS-GEN on a
    general-engine domain, inside systems.os_engine)."""
    from ..systems import os_names
    return os_names()[0] if system == "os" else NAME.get(system, system)


ALSO = "; also "          # D-208: obench.report.campaign joins an answer-gate and a D-184 reason with it


def _plains(reason: str) -> list:
    """Every reason one exclusion text gives (D-208: an answer-gate reason and a D-184 one), plain."""
    r = re.sub(r"^answer gate: ", "", reason or "")
    i = r.find(ALSO + "failed executions in a serial latency unit")
    return [_plain(r[:i]), _plain(r[i + len(ALSO):])] if i >= 0 else [_plain(r)]


def _plain(reason: str):
    r = re.sub(r"^answer gate: ", "", reason or "")
    m = re.search(r"G-20: empty answers in (\d+) of (\d+)", r)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.search(r"not passed in \d+ of (\d+) literal sets: answers differ in (\d+) \(.*?\); (OpenSearch|ClickHouse) "
                  r"HTTP (\S+) in (\d+) of \d+", r)
    if m:                       # D-229: from the literal sets' own entries
        return "The two systems return different answers in %s of %s literal sets, and %s answered HTTP %s in %s " \
               "(TC-VAL-01)." % (m.group(2), m.group(1), m.group(3), m.group(4), m.group(5))
    m = re.search(r"error in \d+ of \d+ literal sets: (OpenSearch|ClickHouse) HTTP (\S+) in (\d+) of (\d+)"
                  r"(?: \((.*?)\))?(?:; |$)", r)
    if m:
        return "%s answered HTTP %s in %s of %s literal sets (TC-VAL-01)%s." % (
            m.group(1), m.group(2), m.group(3), m.group(4), (": " + m.group(5).rstrip(".")) if m.group(5) else "")
    m = re.search(r"mismatch in \d+ of (\d+) literal sets \((\d+) error, (\d+) mismatch\)", r)
    if m:                       # D-208: some sets errored, some answered differently
        e = re.search(r"execution failed: (os|ch) (?:error|rejected)", r)
        return "The two systems return different answers in %s of %s literal sets, and %s returns an error in %s " \
               "(TC-VAL-01)." % (m.group(3), m.group(1), _name(e.group(1)) if e else "a system", m.group(2))
    m = re.search(r"mismatch in (\d+) of (\d+) literal sets(?! \(\d+ error)(?: \(the other ([^)]*)\))?", r)
    if m:                       # D-232: how many sets answered differently, and the others
        return "The two systems return different answers in %s of %s literal sets%s (TC-VAL-01)." % (
            m.group(1), m.group(2), (", the other " + m.group(3)) if m.group(3) else "")
    if "mismatch" in r:
        return "The two systems return different answers (TC-VAL-01)."
    if "G-13" in r:
        return "The %s answer hits a PPL result-size or join limit (G-13)." % _name("os")
    m = re.search(r"execution failed: (os|ch) error", r)
    if m:
        return "%s returns an error for this query as written (TC-VAL-01)." % _name(m.group(1))
    if r.startswith("failed executions in a serial latency unit"):
        return "Failed executions in a serial latency unit (D-184)."
    return r


def reason(per_run: list) -> str:
    """Why a campaign left a query out (its exclusion row: one reason per round), as the concise view words it."""
    hit = [(i + 1, p) for i, x in enumerate(per_run or []) if x for p in _plains(x)]
    if not hit:
        return "Not kept by every round's answer gate."
    g20 = [p for _, p in hit if isinstance(p, tuple)]
    parts = []
    if g20:
        ks = sorted({k for k, _ in g20})
        parts.append("Too many empty answers: %s of %d literal sets returned no rows (G-20, limit 25%%)." % (
            str(ks[0]) if len(ks) == 1 else "%d-%d" % (ks[0], ks[-1]), g20[0][1]))
    seen = []
    for _, p in hit:
        if isinstance(p, str) and p not in seen:
            seen.append(p)
    txt = " ".join(parts + seen)
    if len({r for r, _ in hit}) < len(per_run):
        rs = sorted({r for r, _ in hit})
        txt += " (%s %s)" % ("round" if len(rs) == 1 else "rounds", ", ".join(str(r) for r in rs))
    return txt


def serial_failure_text(s: dict) -> str:
    kinds = ", ".join("%s %s" % (v, k) for k, v in sorted((s.get("kinds") or {}).items()))
    return "%s %s round %s: %s of %s executions failed%s%s%s" % (
        _name(s.get("system")), s.get("test"), s.get("round"), s.get("failed"), s.get("total"),
        (" (%s)" % kinds) if kinds else "", ("; " + "; ".join(s.get("reasons") or [])) if s.get("reasons") else "",
        ("; over-limit probe %s" % s["probe"]) if s.get("probe") else "")


# ------------------------------------------------------------------ one campaign

def _queries(doc):
    return (doc.get("merged") or {}).get("queries") or {}


def _qrows(doc):
    """The per-query medians of a campaign: the merge's queries, and (D-211) those timed on one system only."""
    mg = doc.get("merged") or {}
    return dict(mg.get("one_system") or {}, **(mg.get("queries") or {}))


def own_set(doc) -> list:
    return list(((doc.get("merged") or {}).get("common") or {}).get("ids") or [])


def rounds_of(doc) -> int:
    return len(((doc.get("merged") or {}).get("overall") or {}).get("per_stack") or []) or 1


def score(doc, ids) -> dict:
    """The campaign's OS/CH geometric mean over the queries ids, with OpenSearch's and ClickHouse's geometric mean
    hot medians, and a 95% CI by the normal approximation over the per-round log bootstrap SDs (None when a report
    lacks them)."""
    q = _queries(doc)
    ids = [x for x in ids if (q.get(x) or {}).get("geomean")]
    out = {"n": len(ids), "geomean": geo([q[x]["geomean"] for x in ids]), "os_ms": geo([q[x].get("os_ms") for x in ids]),
           "ch_ms": geo([q[x].get("ch_ms") for x in ids]), "lo": None, "hi": None}
    R = rounds_of(doc)
    sds = [q[x].get("per_stack_log_sd") for x in ids]
    if ids and out["geomean"] and all(isinstance(s, list) and len(s) == R and all(
            isinstance(v, (int, float)) for v in s) for s in sds):
        se = math.sqrt(sum(v * v for s in sds for v in s)) / (R * len(ids))
        out["lo"], out["hi"] = out["geomean"] * math.exp(-Z95 * se), out["geomean"] * math.exp(Z95 * se)
    return out


def first_run(doc, ids) -> dict:
    pt = (((doc.get("tests") or {}).get("per_test") or {}).get("TC-SER-02")) or {}
    r = [ratio(((pt.get(x) or {}).get("os") or {}).get("geomean_ms"), ((pt.get(x) or {}).get("ch") or {}).get("geomean_ms"))
         for x in ids]
    r = [x for x in r if x]
    return {"geomean": geo(r), "n": len(r)}


def floors(doc) -> dict:
    pt = ((doc.get("tests") or {}).get("per_test") or {})
    c1, c2 = pt.get("TC-CAL-01") or {}, pt.get("TC-CAL-02") or {}
    out = {"cal01": {s: (c1.get(s) or {}).get("geomean_p50") for s in ("os", "ch")}, "cal02": {}}
    for s in ("os", "ch"):
        d = (c2.get(s) or {}).get("differences")
        if d is None:
            rs = (c2.get(s) or {}).get("rounds") or {}
            d = (rs.get(sorted(rs)[0]) or {}).get("differences") if rs else None
        out["cal02"][s] = {k: d.get(k) for k in ("engine_minus_frontend_p50_ms", "pull_unique_minus_engine_p50_ms",
                                                 "pull_same_minus_engine_p50_ms")} if d else None
    return out


IDENT_KEYS = ("system", "external", "endpoint", "region", "domain_name", "arn", "arn_source", "os_version",
              "os_engine_version", "data_nodes", "masters", "topology_source", "az_id", "az_choice", "ch_versions",
              "nodes_read", "health",   # D-205: an external domain's nodes; D-219: the run's cluster health
              "os_build", "os_build_date", "os_lucene_version",   # D-271: the build GET / answered
              "domain_config", "domain_config_source")             # D-275: the domain configuration
SRC_VERSION = "read from the domain (GET /)"
SRC_DECLARED = "declared by the domain owner, not verified"
# D-242: as obench.report.osident.AZ_NOTE: the AZ choice is the deploy configuration's note, not a measurement
AZ_NOTE = "how it was chosen, as the deploy configuration notes it (not a measurement this run recorded): "


def _ebs(e) -> str | None:
    e = _dict(e)
    return ("%s GiB / %s IOPS / %s MiB/s per node" % (e.get("gb"), e.get("iops"), e.get("throughput"))
            if e.get("gb") else None)


def provenance(e: dict, h: dict) -> dict:
    """D-207: where each value of a run's setup comes from: the version read from the domain, the topology and
    storage deployed by the stack or declared by an external domain's owner, and the AZ: for an external domain the
    AZ ID of our stack's subnet (the domain's own AZ is not known), with how it was chosen."""
    o = _dict(_dict(h).get("os"))
    dec = _dict(o.get("declared"))
    ext = bool(e.get("external"))
    st = (dec.get("storage") if ext else _ebs(o.get("ebs"))) or None
    hc = _dict(e.get("health"))
    n, dn = hc.get("nodes") or [], hc.get("data_nodes") or []
    conf = len(n) == 1 and len(dn) == 1          # D-219: one node count over every health read of the run
    topo = e.get("topology_source") or (SRC_DECLARED if ext else "deployed by the stack")
    counts = (("%d nodes, all data" % n[0]) if n[0] == dn[0] else ("%d nodes, %d data, %d not data" % (
        n[0], dn[0], n[0] - dn[0]))) if conf else None
    hs = ("%s, confirmed by the run's cluster health (%d reads of %d units, all agree)" % (
        counts, hc.get("reads") or 0, hc.get("units") or 0) if conf else None)
    if conf:                    # D-227: the health reads give node and data-node counts only
        topo = ("node counts confirmed: %s; instance types, storage and the role of any non-data node %s" % (
            hs, SRC_DECLARED) if ext else "deployed by the stack; node counts confirmed: %s" % hs)
    return {"version_source": SRC_VERSION if e.get("os_version") else None,
            "topology_source": topo,
            "data_source": (("%d data nodes of %s; instance type %s" % (dn[0], hs, SRC_DECLARED))
                            if conf and ext else topo),
            "managers_source": ((("%s; that the %d non-data nodes are dedicated cluster managers, and their instance "
                                  "type, are the domain owner's declaration, not verified" % (hs, n[0] - dn[0]))
                                 if n[0] > dn[0] else ("no dedicated cluster managers: %s; that the data nodes are "
                                                       "cluster-manager eligible is the domain owner's declaration, "
                                                       "not verified" % hs))
                                if conf and ext else topo),
            "storage": st or ("not declared by the domain owner" if ext else None),
            "storage_source": (SRC_DECLARED if ext and st else "deployed by the stack" if st else None),
            "az_text": ("our stack: %s (domain AZ not known)" % e.get("az_id") if ext else e.get("az_id")),
            # D-242: the AZ choice is the deploy configuration's note, not a measurement of the run
            "az_source": ("the AZ ID of our stack's subnet%s; the domain owner declared %s" % (
                "; " + AZ_NOTE + e["az_choice"] if e.get("az_choice") else "", dec.get("az") or "no AZ") if ext else
                "deployed by the stack (its subnet and the domain)"),
            "declared_az": dec.get("az")}


def identities(doc) -> list:
    sysd = doc.get("systems") or {}
    ids, vers, hw = sysd.get("os_identity") or {}, sysd.get("versions") or {}, sysd.get("hardware") or {}
    out = []
    for r in doc.get("runs") or []:
        rid = r.get("run_id")
        i = ids.get(rid)
        if i:
            e = {k: i.get(k) for k in IDENT_KEYS}
        else:              # a report built before D-188: what the versions and hardware records say
            v, h = vers.get(rid) or {}, hw.get(rid) or {}
            ms = (h.get("os") or {}).get("masters") or {}
            e = {k: None for k in IDENT_KEYS}
            e.update({"os_version": v.get("os_version_number"), "os_engine_version": v.get("os_engine_version"),
                      "region": h.get("region"), "az_id": h.get("az_id"), "ch_versions": v.get("ch_versions"),
                      "data_nodes": "%s x %s" % ((h.get("os") or {}).get("count"), (h.get("os") or {}).get(
                          "instance_type")) if h.get("os") else None,
                      "masters": ("%s x %s" % (ms.get("count"), ms.get("instance_type"))) if ms.get("count") else None,
                      "endpoint": "not recorded (report built before D-188)"})
        e["run"] = rid
        e["round"] = (r.get("rounds") or [None])[0]
        e.update(provenance(e, hw.get(rid) or {}))
        out.append(e)
    return out


def campaign_entry(doc: dict, name: str, common: list) -> dict:
    from ..systems import os_engine
    from .osengine import doc_mode
    with os_engine(doc_mode(doc)):              # D-417: the campaign's own OpenSearch name in its texts
        return _campaign_entry(doc, name, common)


def _campaign_entry(doc: dict, name: str, common: list) -> dict:
    mg = doc.get("merged") or {}
    o = mg.get("overall") or {}
    own = own_set(doc)
    ing = mg.get("ingest") or {}
    recs = [r.get("record") or {} for r in doc.get("runs") or []]
    plans = [r.get("plan") or {} for r in doc.get("runs") or []]
    sc_own = score(doc, own)
    q = _queries(doc)
    return {
        "name": name, "tier": tier_of(doc), "flavour": flavour(doc), "rounds": rounds_of(doc),
        "code_trees": sorted({str(r.get("code_hash"))[:12] for r in recs if r.get("code_hash")}),
        "plans": sorted({"%s %s" % (p.get("name"), str(p.get("hash") or "")[:12]) for p in plans if p.get("name")}),
        "tests_ran": list((doc.get("tests") or {}).get("tests_ran") or []),
        "manifest": [((doc.get("systems") or {}).get("datasets") or {}).get(t, {}).get("manifest_sha256")
                     for t in sorted(((doc.get("systems") or {}).get("datasets") or {}))],
        "common": score(doc, common), "own": dict(sc_own, published=o.get("geomean"), per_round=o.get("per_stack") or [],
                                                  per_round_ci=o.get("per_stack_ci") or []),
        "first_run": {"common": first_run(doc, common), "own": first_run(doc, own)},
        "load": {s: (ing.get(s) or {}).get("mean") for s in ("os", "ch")},
        "floors": floors(doc),
        "excluded": [{"qid": e["qid"], "reason": reason(e.get("per_run"))} for e in doc.get("exclusions") or []],
        "serial_failures": [{"qid": s.get("query"), "text": serial_failure_text(s)} for s in doc.get("serial_failures") or []],
        "identity": identities(doc),
        "sensitivity": sensitivity(doc), "cost": cost(doc, flavour(doc)["external"]), "ingest": ingest(doc),
        "cal": cal(doc), "val01": val01(doc), "attempts": attempts(doc), "serial": serial(doc),
        "failures": failures(doc), "warmups": warmups(doc), "stack_hw": stack_hw(doc), "setup": setup(doc),
        "timed": timed(doc), "cluster_settings": cluster_settings(doc), "shard_placement": shard_placement(doc),
        "cluster_settings_in_report": isinstance(_dict(doc.get("systems")).get("os_cluster_settings"), dict),  # D-287
        "benchmark_settings": benchmark_settings(doc),                                              # D-280
        "missing": [k for k, ok in (("per-query bootstrap spread (per_stack_log_sd)",
                                     all(isinstance((v or {}).get("per_stack_log_sd"), list) for v in q.values())),
                                    ("catalog categories", bool((doc.get("catalog") or {}).get("categories"))),
                                    ("plan", any(plans)), ("identity block (D-188)",
                                                           bool((doc.get("systems") or {}).get("os_identity"))))
                    if not ok],
    }


# ------------------------------------------------------------------ D-197: what the comparison view shows besides

def _dict(x) -> dict:
    return x if isinstance(x, dict) else {}


def _pt(doc, tid):
    return _dict(((doc.get("tests") or {}).get("per_test") or {}).get(tid))


def _rkeys(d) -> list:
    """The round keys of a per-round dict ("1", "2", ...), in round order."""
    return sorted((d or {}), key=lambda k: (0, int(k)) if str(k).isdigit() else (1, str(k)))


def _num(x):
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) else None


def sensitivity(doc) -> list:
    """Per round, the headline with the queries left out for failed executions added back (D-184's sensitivity)."""
    out = []
    for r in doc.get("runs") or []:
        s = r.get("sensitivity") or {}
        o = s.get("overall") or {}
        if _num(o.get("geomean")) is not None:
            out.append({"round": (r.get("rounds") or [None])[0], "geomean": o.get("geomean"), "n": o.get("n"),
                        "added": list(s.get("added") or []),
                        # D-220: the value each failed execution was counted at, and the queries not added back
                        "values": {q: list(v) for q, v in sorted(_dict(s.get("values")).items(), key=lambda kv: qkey(kv[0]))
                                   if isinstance(v, list)},
                        "other_gate": list(s.get("other_gate") or [])})
    return out


def cost(doc, external=False) -> list:
    """Per round the list-price estimate (D-200): hours, $/h and $ of the stack as recorded, and our own cost: with
    an external OpenSearch domain (not in the stack, its owner pays for it) the round's $/h less the OpenSearch
    part, the domain's list price apart (`external_os_*`). A report built before D-200 has no `own_usd`: the same
    numbers from its $/h and its OpenSearch part (`sut_usd_per_h.os`)."""
    c = (doc.get("tests") or {}).get("cost") or {}
    out = []
    for k in _rkeys(c):
        v = c[k]
        if not isinstance(v, dict):
            continue
        h, rate = _num(v.get("hours")), _num(v.get("usd_per_h"))
        osp = _num(_dict(v.get("sut_usd_per_h")).get("os"))
        ext = bool(v.get("os_external")) if "os_external" in v else bool(external)
        own_h = _num(v.get("own_usd_per_h")) if "own_usd_per_h" in v else (
            (rate - (osp or 0)) if ext and rate is not None else rate)
        e = {"round": int(k) if str(k).isdigit() else k, "hours": h, "usd": _num(v.get("usd")), "usd_per_h": rate,
             "own_usd_per_h": own_h, "own_usd": _num(v.get("own_usd")) if "own_usd" in v else (
                 h * own_h if h is not None and own_h is not None else None),
             "os_external": ext, "external_os_usd_per_h": osp if ext else None,
             "external_os_usd": (h * osp if h is not None and osp is not None else None) if ext else None,
             # D-213: the round's cost is its scored attempt's; the earlier attempts' stack hours apart
             "scored_attempt_only": bool(v.get("scored_attempt_only")),
             "earlier_attempts": [{k: x.get(k) for k in ("attempt", "start", "end", "next_start", "running_h",
                                                          "halted_h", "usd_per_h", "running_usd", "halted_usd",
                                                          "halted_up", "restart_start", "restart_states",
                                                          "restart_h", "restart_usd", "end_record")}
                                  for x in v.get("earlier_attempts") or [] if isinstance(x, dict)]}
        out.append(e)
    return out


def attempts(doc) -> list:
    """D-202: per round run, its job's attempt history as the merged build recorded it (campaign-report.json
    runs[].attempts, from the engine's campaign state); a report built before has none."""
    out = []
    for r in doc.get("runs") or []:
        a = [x for x in r.get("attempts") or [] if isinstance(x, dict)]
        if a:
            cur = next((x for x in a if x.get("current")), a[-1])
            out.append({"run": r.get("run_id"), "round": (r.get("rounds") or [None])[0], "attempt": cur.get("attempt"),
                        "of": len(a), "start": cur.get("start"), "first_event": cur.get("first_event"),
                        "earlier": [dict({k: x.get(k) for k in ("attempt", "start", "end", "outcome", "ended_by",
                                                                 "auto")},
                                         cause=_dict(x.get("cause")).get("text"))      # D-212: from its own records
                                    for x in a if x is not cur]})
    return out


def _n(c, one, many):
    return "{:,} {}".format(c, one if c == 1 else many)


def load_errors_text(le) -> str | None:
    """D-283: one line of a load's errors, from the round's load-errors record in the merged report
    (tests.per_test["TC-ING-01"][system]["load_errors"][round], obench.loaderrors.summarize): per target every group
    with its count and what became of it ("spans: 1 bulk re-sent after HTTP 502, accepted"); None when the load had
    none (or the report has no such record)."""
    parts = []
    for tgt, v in sorted(_dict(_dict(le).get("targets")).items()):
        m = re.match(r"^obench-([a-z]+)-", str(tgt))
        gs = []
        for g in _dict(v).get("groups") or []:
            g = _dict(g)
            c = int(_num(g.get("count")) or 0)
            if not c:
                continue
            st, typ, kind = str(g.get("status")), str(g.get("type") or "-"), g.get("kind")
            http = st.isdigit()
            what = _n(c, *{"item": ("item", "items"), "insert": ("insert", "inserts")}.get(kind, ("bulk", "bulks")))
            if kind == "item":
                head = "%s at status %s%s" % (what, st, "" if typ == "-" else " " + typ)
            else:
                head = "%s %s" % (what, ("answered HTTP " + st) if http else ("got " + st if st.startswith("no ")
                                                                                 else st))
            rs, acc = int(_num(g.get("resent")) or 0), g.get("accepted_after_resend")
            un, ns = int(_num(g.get("unresolved")) or 0), int(_num(g.get("not_stored")) or 0)
            if kind != "item" and rs == c and acc == c:
                gs.append("%s re-sent after %s, %s" % (what, ("HTTP " + st) if http else st,
                                                       "accepted" if c == 1 else "all accepted"))
                continue
            how = []
            if rs:
                how.append("%s re-sent%s" % ("{:,}".format(rs), "" if acc is None else " ({:,} accepted after the "
                                             "re-send)".format(int(_num(acc) or 0))))
            if un:
                how.append("{:,} unresolved".format(un))
            if ns:
                how.append("{:,} not stored".format(ns))
            gs.append(head + (": %s" % ", ".join(how) if how else ""))
        if gs:
            parts.append("%s: %s" % (m.group(1) if m else tgt, "; ".join(gs)))
    return "; ".join(parts) or None


def ingest(doc) -> list:
    """TC-ING-01 per round and system: rows, seconds, rows/s, per target the time to queryable and to settled, and the
    load's errors (D-283)."""
    pt = _pt(doc, "TC-ING-01")
    out = {}
    for s in ("os", "ch"):
        d = _dict(pt.get(s))
        tim = _dict(d.get("timings"))
        for k in _rkeys(d.get("rounds")):
            v = _dict((d.get("rounds") or {})[k])
            tk = _dict(tim.get(k))
            out.setdefault(k, {"round": int(k) if str(k).isdigit() else k, "os": None, "ch": None})[s] = {
                "rows": _num(v.get("rows")), "seconds": _num(v.get("seconds")), "rows_per_s": _num(v.get("rows_per_s")),
                "load_errors": load_errors_text(_dict(d.get("load_errors")).get(k)),
                "targets": {t: {"queryable_s": _num((x or {}).get("time_to_queryable_s")),
                                "settled_s": _num((x or {}).get("time_to_settled_s")),
                                "note": (x or {}).get("note") or None,          # D-214: "not settled after N s"
                                "watch_max_s": _num((x or {}).get("watch_max_s")),    # D-221
                                # D-226: when the settle watch began after the last write, whether the settled time
                                # is a reading, and how many polls found the target queryable
                                "watch_began_s": _num((x or {}).get("watch_began_s")),
                                "settled_measured": (x or {}).get("settled_measured"),
                                "queryable_polls": _num((x or {}).get("queryable_polls"))}
                            for t, x in sorted(tk.items()) if isinstance(x, dict)}}
    return [out[k] for k in _rkeys(out)]


CAL_KEYS = ("frontend", "engine", "pull_unique", "pull_same")


def cal(doc) -> list:
    """TC-CAL-01 (the lightest request) and TC-CAL-02 (front end, query engine, 100 rows by id) p50 ms per round."""
    c1, c2 = _pt(doc, "TC-CAL-01"), _pt(doc, "TC-CAL-02")
    keys = sorted({k for s in ("os", "ch") for d in (c1, c2) for k in _dict(_dict(d.get(s)).get("rounds"))},
                  key=lambda k: (0, int(k)) if str(k).isdigit() else (1, str(k)))
    out = []
    for k in keys:
        e = {"round": int(k) if str(k).isdigit() else k}
        for s in ("os", "ch"):
            a = _dict(_dict(_dict(c1.get(s)).get("rounds")).get(k))
            b = _dict(_dict(_dict(c2.get(s)).get("rounds")).get(k))
            e[s] = dict({"ping": _num(a.get("p50"))}, **{x: _num(_dict(b.get(x)).get("p50")) for x in CAL_KEYS})
        out.append(e)
    return out


def val01(doc) -> list:
    pt = _pt(doc, "TC-VAL-01")
    """TC-VAL-01 per round: the outcome counts (D-209: mismatch too, and the queries the unit checked, which they add
    up to; an outcome the counts do not name occurred 0 times; a report built before has no `checked`: their sum),
    the scored count and the mismatched queries."""
    out = []
    for k in _rkeys(pt):
        v = pt[k]
        if not isinstance(v, dict):
            continue
        c = _dict(v.get("counts"))
        e = {"round": int(k) if str(k).isdigit() else k,
             **{x: (_num(c.get(x)) or 0) if c else None for x in ("match", "approx", "error", "mismatch")},
             "scored": _num(v.get("scored"))}
        e["checked"] = _num(v.get("checked")) if _num(v.get("checked")) is not None else (
            sum(x for x in (_num(c.get(y)) for y in c) if x is not None) if c else None)
        e["mismatch_ids"] = list(_dict(v.get("by_outcome")).get("mismatch") or [])
        e["error_ids"] = list(_dict(v.get("by_outcome")).get("error") or [])
        out.append(e)
    return out


def serial(doc) -> dict:
    """D-210: the serial pass's limits (TC-SER-01's parameters), or {} for a report built before."""
    sp = _dict((doc.get("tests") or {}).get("serial_params"))
    return {k: _num(sp.get(k)) for k in ("warmup", "min_iter", "max_iter", "max_s", "timeout_s") if k in sp}


def failures(doc) -> list:
    """D-184's failed executions in timed units: query, system, test, round, failed of total, HTTP codes, first
    reason."""
    return [{"qid": s.get("query"), "system": s.get("system"), "test": s.get("test"), "round": s.get("round"),
             "failed": s.get("failed"), "total": s.get("total"), "http": [h for h in s.get("http") or []],
             "reason": (s.get("reasons") or [None])[0]} for s in doc.get("serial_failures") or []]


def warmups(doc):
    """D-233: the failed warm-up executions of the campaign's TC-SER-01 units (recorded, not scored): query, system,
    round, failed of total, HTTP codes and kinds; None for a report built before (it did not record them)."""
    if not isinstance(doc.get("warmup_failures"), list):
        return None
    return [{"qid": s.get("query"), "system": s.get("system"), "round": s.get("round"), "failed": s.get("failed"),
             "total": s.get("total"), "http": [h for h in s.get("http") or []],
             "kinds": dict(_dict(s.get("kinds")))} for s in doc["warmup_failures"] if isinstance(s, dict)]


def timed(doc) -> list:
    """D-225: the queries the campaign timed (TC-SER-01, any system)."""
    return sorted(_pt(doc, "TC-SER-01"), key=qkey)


def _flat(d, p="") -> dict:
    out = {}
    for k, v in sorted(_dict(d).items()):
        if isinstance(v, dict):
            out.update(_flat(v, p + str(k) + "."))
        else:
            out[p + str(k)] = v
    return out


def endpoint_kind(url) -> str | None:
    """D-230: which environment of the service an endpoint is on, from the service label of its host name
    (<domain>.<region>.<service label>.amazonaws.com): `es` is the service's production endpoint, `es-<name>` an
    environment of that name."""
    h = str(url or "").split("//", 1)[-1].split("/", 1)[0].lower()
    lb = h.split(".")
    if len(lb) < 5 or lb[-2:] != ["amazonaws", "com"]:
        return None
    svc = lb[-3]
    if svc == "es":
        return "the service's production endpoint"
    if svc.startswith("es-") and len(svc) > 3:
        return "a %s environment of the service, not its public production endpoint" % svc[3:]
    return None


def setup(doc) -> dict:
    """D-230: what the setup table names beside the identity: the endpoint's environment, the engine mode, the live
    index settings (per index kind, flattened), the dataset, the code tree and the ClickHouse/ClickStack hardware,
    each with its source."""
    sysd = _dict(doc.get("systems"))
    rid = next((r.get("run_id") for r in doc.get("runs") or []), None)
    h = _dict(_dict(sysd.get("hardware")).get(rid))
    o = _dict(h.get("os"))
    idn = _dict(_dict(sysd.get("os_identity")).get(rid))
    ext = bool(o.get("external") or idn.get("external"))
    ep = o.get("endpoint") or idn.get("endpoint")
    ix = {}
    for name, v in sorted(_dict(_dict(_dict(sysd.get("os_live")).get(rid)).get("indices")).items()):
        m = re.match(r"^obench-([a-z]+)-", str(name))
        ix[m.group(1) if m else str(name)] = _flat(_dict(v).get("settings"))
    ds = _dict(sysd.get("datasets"))
    t = sorted(ds)[0] if ds else None
    rec = _dict(next((r.get("record") for r in doc.get("runs") or []), None))
    return {"endpoint": ep, "endpoint_kind": endpoint_kind(ep),
            "engine_mode": o.get("engine_mode"),
            "engine_mode_source": ("the stack's deploy config (env.json os.engine_mode)" if o.get("engine_mode") else
                                   ("not recorded: the domain is in another account, whose describe-domain we cannot "
                                    "read" if ext else "not recorded")),
            "index_settings": ix,
            "index_settings_source": ("the live index settings the run read at TC-ING-01 (os-indices.json, %s)" %
                                      _dict(_dict(sysd.get("os_live")).get(rid)).get("captured_at")) if ix else None,
            "dataset": {"tier": t, "rows": ({k: _num(_dict(_dict(ds.get(t)).get("rows")).get(k)) for k in ("logs", "spans")}
                                            if t and isinstance(_dict(ds.get(t)).get("rows"), dict) else None),
                        "manifest": _dict(ds.get(t)).get("manifest_sha256") if t else None,
                        "source": "the run's dataset-summary.json and versions.lock.json"},
            "code_tree": (str(rec.get("code_hash"))[:12] if rec.get("code_hash") else None),
            "code_tree_source": "the engine's job record (code_hash, as the engine recorded it; not hashed from the "
                                "run's files)",
            "hw_source": "the stack's deploy config (env.json)"}


def cluster_settings(doc) -> dict | None:
    """D-271: the cluster settings record (obench.report.clustersettings.run_record) of the campaign's first round,
    None when the report holds none (built before D-271, or the round has no G-14 record)."""
    rid = next((r.get("run_id") for r in doc.get("runs") or []), None)
    rec = _dict(_dict(_dict(doc.get("systems")).get("os_cluster_settings")).get(rid))
    return rec or None


def shard_placement(doc) -> str:
    """D-274: the shard placement line of the campaign's first round (obench.report.shardplacement.line, stored in
    its record), "not recorded" when the report holds none."""
    rid = next((r.get("run_id") for r in doc.get("runs") or []), None)
    rec = _dict(_dict(_dict(doc.get("systems")).get("os_shard_placement")).get(rid))
    return rec.get("line") if isinstance(rec.get("line"), str) else "not recorded"


# D-280: the content opensearch/cluster-settings.json had while the repository held it (D-133; removed by D-270), by
# its sha256 (the one version, `git log -- schemas/opensearch/cluster-settings.json`): a run whose versions.lock.json
# names this hash set these settings at prepare, and G-14 checked them
PIN_FILE = "opensearch/cluster-settings.json"
PIN_FILES = {"9203d5d71691f3bbb7a5bdae3fa821cf4328c451f9718246edeabef2b6572896":
             {"persistent": {"search.concurrent.max_slice_count": 8}}}
BY_BENCHMARK = "set by the benchmark, D-133"


RUNS_SRC = "the schema files its runs recorded (versions.lock.json, D-286)"
TREE_SRC = "the schema files of the tree that built its merged report (a report built before D-286)"
FORM_SRC = "the form of its G-14 record (D-271 came with the code that removed the cluster-settings file)"
NONE_TEXT = "none (its code tree has no cluster-settings file, D-270)"
NOT_IN_REPORT = "not in this merged report (built before D-271)"


def _pin_settings(h, source: str) -> dict:
    """D-280: what the benchmark set, from the hash its tree had for opensearch/cluster-settings.json (None: no
    file)."""
    if not h:
        return {"recorded": True, "set": {}, "source": source, "text": NONE_TEXT}
    body = PIN_FILES.get(str(h))
    if body is None:
        return {"recorded": True, "set": None, "source": source, "text": "the settings of %s (sha256 %s) at prepare, "
                "checked by G-14 (D-133); their values are not known to this code" % (PIN_FILE, str(h)[:16])}
    st = {k: {"value": v, "source": sec} for sec in sorted(body) for k, v in sorted(_dict(body[sec]).items())}
    from .clustersettings import value_text
    return {"recorded": True, "set": st, "source": source, "text": "%s at prepare, checked by G-14 (%s, sha256 %s, "
            "D-133)" % (", ".join("%s: %s (%s)" % (k, value_text(v["value"]), v["source"]) for k, v in st.items()),
                        PIN_FILE, str(h)[:16])}


def benchmark_settings(doc) -> dict:
    """D-280, D-286: the OpenSearch cluster settings the benchmark itself set on the campaign's domain: a tree that held
    opensearch/cluster-settings.json set that file's settings at prepare and G-14 checked them (D-133); a tree without
    it set none (D-270). Read from the schema files the campaign's round runs recorded (systems.schemas.
    run_schema_files, their versions.lock.json, D-286); rounds that recorded different hashes for the file are named
    each. A merged report built before D-286 names only the schema files of the tree that built it (`schema_files`):
    they are used when that tree has the file; else a G-14 record of the D-271 form shows a tree without it (the same
    commit); else "not recorded". {"recorded", "set": {key: {"value", "source"}} ({} for none, None when not known),
    "source", "text"}."""
    sc = _dict(_dict(doc.get("systems")).get("schemas"))
    rs = sc.get("run_schema_files")
    if isinstance(rs, dict):
        by = _dict(rs.get("by_run"))
        hs = {str(rid): (_dict(f).get(PIN_FILE) if isinstance(f, dict) else False) for rid, f in by.items()}
        if not hs or all(v is False for v in hs.values()):
            return {"recorded": False, "set": None, "source": RUNS_SRC,
                    "text": "not recorded (its runs recorded no schema file)"}
        if len({str(v) for v in hs.values()}) > 1:
            each = ["%s: %s" % (rid, "no schema file recorded" if v is False else _pin_settings(v, RUNS_SRC)["text"])
                    for rid, v in sorted(hs.items())]
            return {"recorded": True, "set": None, "source": RUNS_SRC,
                    "text": "differs between its rounds: " + "; ".join(each)}
        return _pin_settings(next(iter(hs.values())), RUNS_SRC)
    sf = _dict(sc.get("schema_files"))
    if not sf:
        return {"recorded": False, "set": None, "source": TREE_SRC,
                "text": "not recorded (the report names no schema file)"}
    if sf.get(PIN_FILE):
        out = _pin_settings(sf[PIN_FILE], TREE_SRC)
        out["text"] += "; from the tree that built its merged report (built before D-286)"
        return out
    from .clustersettings import NEW
    if _dict(cluster_settings(doc)).get("recorded_by") == NEW:
        return dict(_pin_settings(None, FORM_SRC), text=NONE_TEXT[:-1] + "; its G-14 record is of the D-271 form)")
    return {"recorded": False, "set": None, "source": TREE_SRC,
            "text": "not recorded (its merged report, built before D-286, names only the schema files of the tree that "
                    "built it, which has no cluster-settings file)"}


def cluster_settings_cell(r: dict, key: str) -> tuple:
    """D-280, D-286: (text, reading) of one campaign's value of a tracked cluster setting: G-14's reading (D-271; a run
    before D-271 read four settings) as clustersettings.cell gives it, named as the benchmark's own when it equals
    what the benchmark set at prepare (benchmark_settings); for a campaign without that reading, the value the
    benchmark set, named as such; else "not recorded", or "not in this merged report (built before D-271)" when the
    merged report holds no G-14 reading at all (its runs may). `reading` is the value and source alone (None when not
    known), the part two campaigns are compared on."""
    from .clustersettings import NOT_RECORDED, cell, value_text
    c = cell(r.get("cluster_settings"), key)
    b = _dict(_dict(_dict(r.get("benchmark_settings")).get("set")).get(key))
    v = "%s (%s)" % (value_text(b.get("value")), b.get("source")) if b else None
    by = "%s (%s, %s)" % (value_text(b.get("value")), b.get("source"), BY_BENCHMARK) if b else None
    if c != NOT_RECORDED:
        return (by, c) if c == v else (c, c)
    if b:
        return by, v
    if r.get("cluster_settings_in_report") is False:
        return NOT_IN_REPORT, None
    return c, None


def _cs_keys(runs: list) -> list:
    from .clustersettings import ALWAYS
    return list(ALWAYS) + sorted(({k for r in runs for k in _dict(_dict(r.get("cluster_settings")).get("settings"))} |
                                  {k for r in runs for k in _dict(_dict(r.get("benchmark_settings")).get("set"))})
                                 - set(ALWAYS))


def cluster_settings_diff(runs: list) -> list:
    """D-271, D-280, D-286: one row per tracked key whose reading is not the same text on every campaign, and the
    ALWAYS keys; each value as cluster_settings_cell gives it. `known`: the campaigns with a value; `differs`: at
    least two campaigns have one and they are not all the same; `same`: at least two have one and all of them are the
    same; `one_only`: only one campaign has a value (nothing to compare it with). A key with the same value on every
    campaign is not a row: cluster_settings_same lists it."""
    from .clustersettings import ALWAYS
    out = []
    for k in _cs_keys(runs):
        cs = [cluster_settings_cell(r, k) for r in runs]
        vals, known = [c[0] for c in cs], [c[1] for c in cs if c[1] is not None]
        if len(set(vals)) > 1 or k in ALWAYS:
            out.append({"key": k, "values": vals, "known": len(known),
                        "differs": len(known) > 1 and len(set(known)) > 1,
                        "same": len(known) > 1 and len(set(known)) == 1,
                        "one_only": len(known) == 1 and len(runs) > 1})
    return out


def cluster_settings_same(runs: list) -> list:
    """D-286: the tracked keys (not ALWAYS) every campaign has a value for, the same on every one: {"key", "value"}
    (the value as cluster_settings_cell gives it); none for a single campaign."""
    from .clustersettings import ALWAYS
    out = []
    for k in _cs_keys(runs):
        cs = [cluster_settings_cell(r, k) for r in runs]
        if len(runs) > 1 and k not in ALWAYS and len({c[0] for c in cs}) == 1 and all(c[1] is not None for c in cs):
            out.append({"key": k, "value": cs[0][0]})
    return out


def stack_hw(doc) -> dict:
    """ClickHouse's nodes and the clients of the campaign's (first) stack, from its hardware record: "3 x r8g.4xlarge"."""
    hw = _dict((doc.get("systems") or {}).get("hardware"))
    nx = lambda d: "%s x %s" % (d["count"], d["instance_type"]) if d.get("count") and d.get("instance_type") else None
    for r in doc.get("runs") or []:
        h = _dict(hw.get(r.get("run_id")))
        if h:
            return {"ch": nx(_dict(h.get("ch"))), "clients": nx(_dict(h.get("client_spec")))}
    return {"ch": None, "clients": None}


def short_reasons(reason_text: str | None) -> list:
    """D-224: a few words for each reason a left-out text gives, in the order of the text."""
    if not reason_text:
        return []
    hit = []
    m = re.search(r"different answers in (\d+) of (\d+) literal sets, and (\w+) answered HTTP (\S+) in (\d+)",
                  reason_text)
    if m:                       # D-229: each kind of set with its count
        hit.append((m.start(), "answers differ in %s of %s sets; %s HTTP %s in %s of %s (TC-VAL-01)" % (
            m.group(1), m.group(2), m.group(3), m.group(4), m.group(5), m.group(2))))
    m = re.search(r"different answers in (\d+) of (\d+) literal sets(, the other [^(]*)? \(TC-VAL-01\)", reason_text)
    if m:                       # D-232
        hit.append((m.start(), "answers differ in %s of %s sets%s" % (m.group(1), m.group(2), m.group(3) or "")))
    for m in re.finditer(r"(\w+) answered HTTP (\S+) in (\d+) of (\d+) literal sets \(TC-VAL-01\)(?:: ([^.]*(?:\.\w[^.]*)*))?\.",
                         reason_text):
        hit.append((m.start(), "%s HTTP %s in %s of %s (TC-VAL-01)%s" % (m.group(1), m.group(2), m.group(3),
                                                                         m.group(4), (": " + m.group(5)) if m.group(5)
                                                                         else "")))
    keys = (("different answers", "answers differ"), ("G-13", "result limit"), ("error for this query", "error as "
            "written"), ("empty answers", "empty answers"), ("Failed executions", "failed executions"))
    hit += [(reason_text.find(k), v) for k, v in keys if k in reason_text
            and not (k == "different answers" and any(h.startswith("answers differ in") for _, h in hit))]
    return [v for _, v in sorted(hit)] or [reason_text[:40]]


def short_reason(reason_text: str | None) -> str | None:
    """A few words for a table cell, from a left-out reason (reason())."""
    if not reason_text:
        return None
    for k, v in (("different answers", "answers differ"), ("G-13", "result limit"), ("error for this query", "error as "
                 "written"), ("empty answers", "empty answers"), ("Failed executions", "failed executions")):
        if k in reason_text:
            return v
    return reason_text[:40]


def fail_short(f: dict) -> str:
    """'SER-01 503 2/20' (or 'timeout'), the way a cell names one failed-execution record."""
    return "%s %s %s/%s" % (str(f.get("test") or "").replace("TC-", ""), ",".join(str(h) for h in f.get("http") or [])
                            or "timeout", f.get("failed"), f.get("total"))


SHAPES = ("circle", "tri", "sq", "dia", "trid", "plus")      # with the colours --f0..--f5 of the view (Okabe-Ito)


def where(r: dict) -> tuple:
    """D-284: (long, short) of which domain a campaign ran on, from its records: our own (a domain of the benchmark's
    account, deployed by its stack) or not (the identity block, else the hardware record: flavour.external), and the
    environment of the service its endpoint is on (setup.endpoint_kind, from the endpoint's host name): an external
    domain on a named environment is called by that name."""
    m = re.match(r"^a (\S+) environment of the service", str(_dict(r.get("setup")).get("endpoint_kind") or ""))
    env = m.group(1) if m else None
    if r["flavour"]["external"]:
        return (env, env) if env else ("external domain", "ext")
    return ("own domain, %s" % env, "own " + env) if env else ("own domain", "own")


def build_of(r: dict) -> str | None:
    """The build date the campaign's first round read from its domain (GET /, recorded from D-271 on), as a day."""
    d = _dict((r.get("identity") or [None])[0]).get("os_build_date")
    return str(d)[:10] if d else None


def run_labels(runs: list) -> list:
    """(long, short) labels per campaign: the OpenSearch version and which domain it is (D-284: own domain, or the
    service environment of an external one, `where`), then only what tells campaigns of the same version and domain
    apart (dedicated cluster managers, region, AZ IDs, the campaign name); the long label also names the build date of
    a campaign whose same-version campaigns do not all record that same build. The short labels differ right after the
    version ("3.9 own", "3.9 ext", "3.9 ext mgr")."""
    fl = [r["flavour"] for r in runs]
    att = [lambda f: ({"daily": "logs one index per day", "single": "logs single index",
                       "ch-exact": "logs one ch-exact index",
                       "ch-exact-np": "logs one ch-exact index, no pipeline",
                       "ch-exact-gen": "logs one ch-exact index, every field indexed"}.get(
                          f.get("logs_layout"), "logs %s" % (f.get("logs_layout") or "single index")),
                      {"daily": "daily", "single": "single", "ch-exact": "ch-exact", "ch-exact-np": "ch-exact-np",
                       "ch-exact-gen": "ch-exact-gen"}.get(
                          f.get("logs_layout"), "single")),   # D-299, D-367, D-375
           lambda f: ("dedicated managers" if f["dedicated_managers"] else "no dedicated managers",
                      "mgr" if f["dedicated_managers"] else ""),
           lambda f: (f["region"], f["region"]),
           lambda f: ("/".join(f["az_ids"]) or "n/a", "/".join(f["az_ids"]) or "n/a")]
    ver = [re.sub(r"^(\d+\.\d+)\.0$", r"\1", f["os_version"]) for f in fl]     # 3.9.0 -> 3.9
    gen = [f.get("engine") == "general" for f in fl]          # D-417: a general-engine campaign says so first
    wh = [where(r) for r in runs]
    lng = ["OS %s%s %s" % (v, " general engine," if g else "", w[0]) for v, g, w in zip(ver, gen, wh)]
    sht = ["%s%s %s" % (v, " gen" if g else "", w[1]) for v, g, w in zip(ver, gen, wh)]
    ver = [v + (" gen" if g else "") for v, g in zip(ver, gen)]
    for a in att + [None]:
        groups = {}
        for i, s in enumerate(sht):
            groups.setdefault(s, []).append(i)
        clash = [g for g in groups.values() if len(g) > 1]
        if not clash:
            break
        for g in clash:
            vals = [a(fl[i]) if a else (runs[i]["name"], runs[i]["name"]) for i in g]
            if a and len({v[1] for v in vals}) == 1:
                continue
            for i, v in zip(g, vals):
                lng[i] += ", " + v[0]
                sht[i] += (" " + v[1]) if v[1] else ""
    seen = {}
    for i, s in enumerate(sht):                     # still the same (the same campaign twice): number them
        seen[s] = seen.get(s, 0) + 1
        if seen[s] > 1:
            sht[i] += " (%d)" % seen[s]
            lng[i] += " (%d)" % seen[s]
    bd = [build_of(r) for r in runs]
    for i, v in enumerate(ver):
        same = {bd[j] for j in range(len(runs)) if ver[j] == v}
        if bd[i] and len(same) > 1:
            lng[i] += ", build %s" % bd[i]
    return list(zip(lng, sht))


def view_pairs(n: int) -> list:
    """The pairs the view shows: each campaign against the reference, and each against the one before it."""
    out = []
    for i in range(1, n):
        out.append([i, 0])
        if i >= 2:
            out.append([i, i - 1])
    return out


def _rel(p):
    """'1.5x faster' / '3% slower' / 'as fast as' for X/Y = p (X's time over Y's)."""
    if not p:
        return None
    f = 1 / p if p < 1 else p
    if f >= 1.25:
        return "%.1f\u00d7 %s than" % (round(f * 10) / 10, "faster" if p < 1 else "slower")
    pct = round((f - 1) * 100)
    return "about as fast as" if pct < 1 else "%d%% %s than" % (pct, "faster" if p < 1 else "slower")


def _pair_text(p: dict, ch_name: str = "ClickStack"):
    """D-199: ('X% slower than', tail) only when the pair's 95% interval excludes 1; else ('the same within
    measurement spread as', ' (95% CI a-b)'); with no interval (a report built before D-199) the ratio as before and
    a tail that says so. D-240: a direct difference whose normalised interval includes 1 says so in the tail; D-253: so
    does a direct interval that includes 1 while the normalised one excludes it. None without a ratio."""
    rel = _rel((p or {}).get("os"))
    if not rel:
        return None
    lo, hi = p.get("os_lo"), p.get("os_hi")
    if lo is None or hi is None:
        return rel, " (no interval: a report built before D-199)"
    nlo, nhi = p.get("normalised_lo"), p.get("normalised_hi")
    if lo <= 1 <= hi:
        tail = " (95%% CI %.3f-%.3f" % (lo, hi)                                                 # D-215
        nrel = _rel(p.get("normalised")) if nlo is not None and nhi is not None and not nlo <= 1 <= nhi else None
        if nrel:                                                                                # D-253
            tail += "; normalised by %s %s, 95%% CI %.3f-%.3f" % (ch_name, nrel.rsplit(" ", 1)[0], nlo, nhi)
        return "the same within measurement spread as", tail + ")"
    if nlo is not None and nhi is not None and nlo <= 1 <= nhi:
        return rel, " (direct; normalised by %s the same within spread)" % ch_name
    return rel, ""


def _and(xs: list) -> str:
    return xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " and " + xs[-1]


def takeaway(t: dict) -> str:
    """The title of a tier: what the numbers say, from the numbers."""
    runs = t["runs"]
    if len(runs) == 1:
        r = runs[0]
        return "%s on tier %s: OpenSearch takes %s %s's time over %d queries" % (
            r["label"], t["tier"], _x(r["common"]["geomean"]), t["ch_name"], r["common"]["n"])
    pp = {(p["x"], p["y"]): p for p in t["pairs"]}
    parts = []
    for x, y in t["view_pairs"]:
        rel = _pair_text(pp.get((x, y)) or {}, t["ch_name"])
        if rel:
            parts.append("%s is %s %s%s" % (runs[x]["label"], rel[0], runs[y]["label"], rel[1]))
    s = "On tier %s, %s" % (t["tier"], "; ".join(parts) or "the campaigns have no common query")
    fl = [r for r in runs if r["failures"]]
    if fl:
        kinds = sorted({str(h) for r in fl for f in r["failures"] for h in f.get("http") or []}) + (
            ["timeouts"] if any(not f.get("http") for r in fl for f in r["failures"]) else [])
        def who(rs):
            return "every campaign" if len(rs) == len(runs) else _and([r["label"] for r in rs])
        # D-244: "timed executions" as the failed-executions card defines it; D-259: per test, the campaigns that
        # had a failed one in it (the serial_failures rows), so a test is never said to fail where it did not
        tests = sorted({str(f.get("test")) for r in fl for f in r["failures"] if f.get("test")})
        parts = ["in %s on %s" % (t, who([r for r in fl if any(str(f.get("test")) == t for f in r["failures"])]))
                 for t in tests]
        rest = [r for r in fl if any(not f.get("test") for f in r["failures"])]
        if rest:
            parts.append("on %s" % who(rest))
        s += "; timed executions failed %s (%s)" % (_and(parts), ", ".join(("HTTP " + k) if k.isdigit() else k
                                                                        for k in kinds))
    return s


def query_view(docs: list, x: str, runs: list) -> list:
    """Per campaign, the TC-SER-01 tails (geometric means over its rounds), TC-SER-02 first runs, the timed executions
    and why the campaign left the query out, for one query."""
    out = []
    for d, r in zip(docs, runs):
        s1, s2 = _dict(_pt(d, "TC-SER-01").get(x)), _dict(_pt(d, "TC-SER-02").get(x))
        e = {}
        for s in ("os", "ch"):
            rs = _dict(_dict(s1.get(s)).get("rounds"))
            vals = [_dict(rs[k]) for k in _rkeys(rs)]
            e[s + "_p90"] = geo([v.get("p90") for v in vals])
            e[s + "_p99"] = geo([v.get("p99") for v in vals])
            e[s + "_max"] = geo([v.get("max") for v in vals])       # D-201: the tail a few executions support
            e[s + "_n"] = sum(int(v.get("n") or 0) for v in vals) if vals else None
            e[s + "_errors"] = sum(int(v.get("errors") or 0) for v in vals) if vals else None
            e[s + "_exec"] = [v.get("ms") for v in vals] if vals and all(isinstance(v.get("ms"), list) for v in vals) \
                else None
            e[s + "_first"] = _num(_dict(s2.get(s)).get("geomean_ms"))
        ex = next((z["reason"] for z in r["excluded"] if z["qid"] == x), None)
        fs = [f for f in r["failures"] if f["qid"] == x]
        e["timed"] = x in _pt(d, "TC-SER-01")             # D-228: a query the answer check ran only
        e["left_out"] = ex
        # D-224: every reason in the cell: the answer check's, then each failed-execution record
        e["why"] = "; ".join([x for x in short_reasons(ex) if not (fs and x == "failed executions")]
                             + [fail_short(f) for f in fs]) or None
        out.append(e)
    return out


# ------------------------------------------------------------------ the comparison

def _q_var(doc, x, kind) -> float | None:
    """D-199: the sampling variance of log(one query's figure) of a campaign: kind "os", its OpenSearch hot median
    (TC-SER-01 `p50_log_sd` of each round), kind "ratio", its OS/CH ratio (`per_stack_log_sd`); over R rounds the
    figure is the geometric mean of the round values, so the variance is the sum of the round variances over R^2.
    None when a round lacks it."""
    R = rounds_of(doc)
    if kind == "ratio":
        sd = (_queries(doc).get(x) or {}).get("per_stack_log_sd")
        sds = sd if isinstance(sd, list) and len(sd) == R else None
    else:
        rs = _dict(_dict(_dict(_pt(doc, "TC-SER-01").get(x)).get("os")).get("rounds"))
        sds = [_dict(rs[k]).get("p50_log_sd") for k in _rkeys(rs)]
        sds = sds if len(sds) == R else None
    if not sds or not all(_num(v) is not None for v in sds):
        return None
    return sum(v * v for v in sds) / (R * R)


def pair_ci(dx, dy, ids, p) -> dict:
    """D-199: 95% intervals of a pair's direct OpenSearch ratio (os_lo, os_hi) and its ClickHouse-normalised ratio
    (normalised_lo, normalised_hi), by the normal approximation over the queries both scored: var(log ratio) =
    (1/n^2) x the sum over the queries of (var_x + var_y) (_q_var). Within-round sampling only, as the headline's CI
    (D-189); None where a report lacks the spreads."""
    qx, qy = _queries(dx), _queries(dy)
    ids = [x for x in ids if (qx.get(x) or {}).get("geomean") and (qy.get(x) or {}).get("geomean")]
    out = {}
    for f, kind in (("os", "os"), ("normalised", "ratio")):
        vs = [(_q_var(dx, x, kind), _q_var(dy, x, kind)) for x in ids]
        lo = hi = None
        if ids and p.get(f) and all(a is not None and b is not None for a, b in vs):
            se = math.sqrt(sum(a + b for a, b in vs)) / len(ids)
            lo, hi = p[f] * math.exp(-Z95 * se), p[f] * math.exp(Z95 * se)
        out[f + "_lo"], out[f + "_hi"] = lo, hi
    return out


def _cat_doc(docs):
    """The categories, titles and labels of the queries: from the first report that carries them (D-189)."""
    for d in docs:
        c = d.get("catalog") or {}
        if c.get("categories"):
            return c, "the reports"
    return {"categories": {}, "titles": {}, "labels": {}, "order": []}, None


# D-293, D-346: the queries whose ClickHouse text changed while both texts were timed (the decision of each), and the
# label of each form
CH_TEXT_DECISION = {"Q30": "D-293", "Q32": "D-293", "Q2": "D-346", "Q4": "D-346", "Q6": "D-346", "Q27": "D-346",
                    "Q28": "D-346"}
CH_TEXT_QUERIES = tuple(CH_TEXT_DECISION)
CH_FORM_LABEL = {"D-293": {"D-293": "the text before D-293 (lower(Body) LIKE)",
                           "current": "the D-293 text (Body ILIKE)"},
                 "D-346": {"D-346": "the text before D-346 (ORDER BY Timestamp)",
                           "current": "the D-346 text (the sort key's order)"}}


def ch_text_forms(doc) -> dict:
    """{qid: forms} of the ClickHouse texts of CH_TEXT_QUERIES a campaign's runs sent (campaign-report.json
    `ch_text_forms`, D-293). A report built before a revision (not in its `ch_text_decisions`; a report without the
    field covers D-293 only, one without `ch_text_forms` none) is read as runs that sent the revision's earlier form."""
    f = doc.get("ch_text_forms")
    out = {q: list(v or []) for q, v in f.items()} if isinstance(f, dict) else {}
    covered = set(doc.get("ch_text_decisions") or (["D-293"] if isinstance(f, dict) else []))
    for q, dec in CH_TEXT_DECISION.items():
        if dec not in covered:
            out[q] = [dec]
    return out


def ch_text_differs(docs: list, names: list) -> dict:
    """{qid: reason} of the queries of CH_TEXT_QUERIES whose campaigns sent different ClickHouse texts (or one campaign
    both): such a query is no like-for-like comparison, so it leaves the common set (every score, ratio and chart of
    the tier) and its row is marked. A campaign that recorded no text of the query is not counted."""
    out = {}
    for q in CH_TEXT_QUERIES:
        dec = CH_TEXT_DECISION[q]
        fs = [tuple(ch_text_forms(d).get(q) or ()) for d in docs]
        known = {f for f in fs if f}
        if len(known) > 1 or any(len(f) > 1 for f in known):
            sent = ["%s sent %s" % (n, " and ".join(CH_FORM_LABEL[dec].get(x, x) for x in f))
                    for n, f in zip(names, fs) if f]
            out[q] = "ClickHouse text differs (%s): %s" % (dec, "; ".join(sent))
    return out


def tier_compare(docs: list, names: list) -> dict:
    common = None
    for d in docs:
        s = set(own_set(d))
        common = s if common is None else common & s
    differs = ch_text_differs(docs, names)          # D-293, D-346: not compared like for like, out of the common set
    common = sorted((x for x in common or () if x not in differs), key=qkey)
    runs = [campaign_entry(d, n, common) for d, n in zip(docs, names)]
    for i, (r, (lg, sh)) in enumerate(zip(runs, run_labels(runs))):       # D-197
        r.update(label=lg, short=sh, colour=i % len(SHAPES), shape=SHAPES[i % len(SHAPES)])
    cat, cat_src = _cat_doc(docs)
    warnings = []
    man = {m for r in runs for m in r["manifest"] if m}
    if len(man) > 1:
        warnings.append("The dataset manifests differ in this tier (%s): the campaigns did not load the same data."
                        % ", ".join(sorted(x[:12] for x in man)))
    trees = {t for r in runs for t in r["code_trees"]}
    if len(trees) > 1:
        warnings.append("The campaigns ran different code trees (%s): differences in the harness, plans or query "
                        "texts between them can move the numbers." % ", ".join(
                            "%s: %s" % (r["name"], "/".join(r["code_trees"]) or "n/a") for r in runs))
    plans = {p for r in runs for p in r["plans"]}
    if len(plans) > 1:
        warnings.append("The campaigns ran different plans: %s." % "; ".join(
            "%s: %s" % (r["name"], ", ".join(r["plans"]) or "n/a") for r in runs))
    if len({tuple(sorted(r["tests_ran"])) for r in runs}) > 1:
        ref = set(runs[0]["tests_ran"])
        warnings.append("The campaigns ran different tests than the reference %s: %s." % (runs[0]["name"], "; ".join(
            "%s %s" % (r["name"], ", ".join(["+" + t for t in r["tests_ran"] if t not in ref] +
                                           ["-" + t for t in runs[0]["tests_ran"] if t not in r["tests_ran"]]))
            for r in runs[1:] if set(r["tests_ran"]) != ref)))
    for r in runs:
        if r["flavour"]["mixed"]:
            warnings.append("%s: its rounds ran on different OpenSearch flavours." % r["name"])
        if r["missing"]:
            warnings.append("%s: its campaign-report.json lacks %s (built before D-189 or D-188); rebuild its merged "
                            "report for the full comparison." % (r["name"], ", ".join(r["missing"])))
    for x, why in differs.items():
        warnings.append("%s left out of the common set: %s." % (x, why))
    if not cat_src:
        warnings.append("No report carries the query categories: the level and use-case tables are left out.")
    if len(runs) > len(SHAPES):
        warnings.append("More than %d campaigns in this tier: colours and markers repeat." % len(SHAPES))
    chs_ = sorted({str(d.get("ch_system") or "ch") for d in docs})
    ch_name = "ClickStack" if chs_ == ["cs"] else "ClickHouse" if chs_ == ["ch"] else "ClickHouse or ClickStack"
    vp = view_pairs(len(docs))

    def pair(i, j, ids):
        a, b = score(docs[i], ids), score(docs[j], ids)
        p = {"os": ratio(a["os_ms"], b["os_ms"]), "ch": ratio(a["ch_ms"], b["ch_ms"]),
             "normalised": ratio(a["geomean"], b["geomean"]), "n": len(ids)}
        p.update(pair_ci(docs[i], docs[j], ids, p))
        return p

    pairs = [dict(pair(i, j, common), x=i, y=j) for i in range(len(docs)) for j in range(i)]
    labels = cat.get("labels") or {}
    cats = []
    for k in [k for k in cat.get("order") or [] if k in labels] or list(labels):   # the catalog's report order
        ids = [x for x in common if k in ((cat.get("categories") or {}).get(x) or [])]
        if not ids:
            continue
        cats.append({"key": k, "label": labels[k], "n": len(ids),
                     "per_run": [{f: score(d, ids)[f] for f in ("geomean", "os_ms", "ch_ms")} for d in docs],
                     "vs_ref": [pair(i, 0, ids) for i in range(1, len(docs))],
                     "view": [pair(x, y, ids) for x, y in vp]})
    allq = sorted({x for d in docs for x, v in _qrows(d).items() if (v or {}).get("os_ms") or (v or {}).get("ch_ms")}
                  | {e["qid"] for r in runs for e in r["excluded"]}, key=qkey)      # D-228: untimed ones too
    cset = set(common)
    queries = []
    for x in allq:
        per = [{f: (_qrows(d).get(x) or {}).get(g) for f, g in (("os_ms", "os_ms"), ("ch_ms", "ch_ms"),
                                                                  ("ratio", "geomean"))} for d in docs]
        queries.append({"id": x, "title": (cat.get("titles") or {}).get(x) or "", "common": x in cset,
                        "unscored": (cat.get("unscored") or {}).get(x),               # D-218
                        "level": next((k for k in ((cat.get("categories") or {}).get(x) or []) if k.startswith("lvl")),
                                      None),
                        "per_run": per, "ch_spread": spread([p["ch_ms"] for p in per]),
                        "os_spread": spread([p["os_ms"] for p in per]),
                        "vs_ref": [{"os": ratio(per[i]["os_ms"], per[0]["os_ms"]),
                                    "ch": ratio(per[i]["ch_ms"], per[0]["ch_ms"]),
                                    "normalised": ratio(per[i]["ratio"], per[0]["ratio"])} for i in range(1, len(docs))],
                        "view": [ratio(per[a]["os_ms"], per[b]["os_ms"]) for a, b in vp],
                        "detail": query_view(docs, x, runs)})
        if x in differs:
            queries[-1]["ch_text_differs"] = differs[x]                             # D-293
    chs = [q["ch_spread"] for q in queries if q["common"] and q["ch_spread"]]
    cq = [q for q in queries if q["common"]]
    tails = [{k: geo([(q["per_run"][i]["os_ms"] if k == "p50" else q["detail"][i]["os_" + k]) for q in cq])
              for k in ("p50", "p90", "p99")} for i in range(len(docs))]
    tails = [dict(tl, max=geo([q["detail"][i]["os_max"] for q in cq]),
                  n_min=min([q["detail"][i]["os_n"] for q in cq if q["detail"][i]["os_n"]] or [0]) or None,
                  n_max=max([q["detail"][i]["os_n"] for q in cq if q["detail"][i]["os_n"]] or [0]) or None)
             for i, tl in enumerate(tails)]
    uns = {q["id"]: q["unscored"] for q in queries if q.get("unscored")}
    for i, r in enumerate(runs):            # D-218: own set + left out + not scored by design = the queries timed
        r["unscored"] = [q["id"] for q in queries if q.get("unscored") and (
            q["per_run"][i]["os_ms"] or q["per_run"][i]["ch_ms"])]
        r["accounted"] = r["own"]["n"] + len(r["excluded"]) + len(r["unscored"])
        # D-225: what each count is: checked by TC-VAL-01; timed by TC-SER-01; the left-out ones it never timed
        r["checked"] = next((v.get("checked") for v in r["val01"] if v.get("checked") is not None), None)
        r["timed_n"] = len(r["timed"])
        r["untimed"] = [e["qid"] for e in r["excluded"] if e["qid"] not in set(r["timed"])]
    kinds = sorted({k for r in runs for k in r["setup"]["index_settings"]})
    idiff = []                  # D-230: the live index settings that differ between the campaigns of the tier
    for k in kinds:
        for key in sorted({x for r in runs for x in _dict(r["setup"]["index_settings"].get(k))}):
            vals = [_dict(r["setup"]["index_settings"].get(k)).get(key) for r in runs]
            if len({json.dumps(v, sort_keys=True) for v in vals}) > 1:
                idiff.append({"index": k, "key": key, "values": vals})
    out = {"tier": tier_of(docs[0]), "common": {"ids": common, "n": len(common)}, "runs": runs, "pairs": pairs,
           "unscored": uns, "index_settings_diff": idiff, "cluster_settings_diff": cluster_settings_diff(runs),
           "cluster_settings_same": cluster_settings_same(runs),                                   # D-286
           "categories": cats, "queries": queries, "warnings": warnings,
           "ch_spread_geomean": geo(chs), "ch_spread_max": max(chs) if chs else None,
           "ch_name": ch_name, "ch_short": "CS" if ch_name == "ClickStack" else "CH", "view_pairs": vp, "tails": tails}
    out["takeaway"] = takeaway(out)
    one = [r["name"] for r in runs if r["rounds"] == 1]
    out["spread_note"] = ((("Run-to-run spread is not measured (one round each): " if len(one) == len(runs) else
                            "Run-to-run spread is not measured for %s (one round): " % ", ".join(one))
                           + "every interval covers the sampling within a round only.") if one and len(runs) > 1
                          else None)
    return out


def compare(docs: list, names: list | None = None) -> dict:
    wl = sorted({str((d.get("workload") or {}).get("id") or "w1") for d in docs})
    if len(wl) > 1:      # D-309: a W2 headline is never set beside or pooled with a W1 one
        raise ValueError("campaigns of workloads %s cannot be compared on one page" % wl)
    names = list(names or [campaign_name(d) for d in docs])
    tiers, order = {}, []
    for d, n in zip(docs, names):
        t = tier_of(d)
        if t not in tiers:
            tiers[t] = ([], [])
            order.append(t)
        tiers[t][0].append(d)
        tiers[t][1].append(n)
    return {"version": VERSION, "campaigns": names, "tiers": [tier_compare(*tiers[t]) for t in order],
            "method": METHOD}


METHOD = ("Common set: the queries every compared campaign of the tier scored. OS/CH: the geometric mean over the "
          "set of each query's OpenSearch hot median over ClickHouse's (a campaign with several rounds: the geometric "
          "mean over its rounds). 95% CI: normal approximation from each round's spread of the log bootstrap ratios "
          "(per_stack_log_sd); it covers the sampling within each round only, not the stack-to-stack spread, which the "
          "per-round figures show. OpenSearch X / OpenSearch Y: the geometric mean of X's OpenSearch hot medians over "
          "Y's, the direct comparison of the two OpenSearch flavours on their own stacks. Normalised by ClickHouse: "
          "X's OS/CH ratio over Y's, which takes out the difference between the two stacks that ClickHouse, the same "
          "on both, measures. Campaign vs campaign, 95% CI (D-199): normal approximation over the queries both scored, "
          "from each query's bootstrap spread of its OpenSearch median (p50_log_sd, the direct ratio) or of its OS/CH "
          "ratio (per_stack_log_sd, the normalised one); within-round sampling only, not run-to-run spread. A "
          "difference is stated only when its interval excludes 1 (bounds to three decimals, D-215). Not scored by "
          "design (D-180, D-218): the catalog's request-path reference Q0 and any other `scored: false` query, beside "
          "the scored queries and in no score. ClickStack "
          "across campaigns (D-211): the geometric mean of the stacks' ClickStack medians, each campaign's own stack; "
          "a query OpenSearch never answered keeps its ClickStack medians and stays out of every score. Tails (D-201): the p99 from 100 timed "
          "executions, the p90 from 10, else the largest of the n. Cost (D-200, D-222): list-price estimates of "
          "instance hours, from the first unit start to the last unit end of the round, at the on-demand list prices "
          "of the run's env.json (the repository's constants in infra/deploy/topologies.yaml); storage (gp3), data "
          "transfer, S3 and the stack's time outside the units are not in it; an external OpenSearch domain is not "
          "ours and is shown apart. Load times (D-226): time to queryable is polled every second once the unit's whole "
          "load has ended, so a target already complete at the first poll has an upper bound; time to settled is read "
          "by a watch that starts when the load unit ends and polls every 5 s, so a target already settled then shows "
          "only when the watch began.")


def _x(v, nd=2):
    return "-" if v is None else "%.*f\u00d7" % (nd, v)


# ------------------------------------------------------------------ HTML (D-197)

VIEW_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "mission-control", "src")
VIEW_JS, VIEW_CSS = "compare-view.js", "compare.css"
BOOT = ('const root = document.getElementById("cmpd"); const model = JSON.parse(document.getElementById("cmpd-model")'
        '.textContent); if (!root.querySelector(".cmpd-in")) root.innerHTML = renderCompare(model); '
        'attachCompare(root, model);')          # as compare.ts BOOT


def view_files() -> tuple:
    """(js, css) of the comparison view, the files Mission Control's Compare view is built from
    (mission-control/src/compare-view.js and compare.css): one renderer for the CLI page and the dashboard."""
    with open(os.path.join(VIEW_DIR, VIEW_JS), encoding="utf-8") as f:
        js = f.read()
    with open(os.path.join(VIEW_DIR, VIEW_CSS), encoding="utf-8") as f:
        css = f.read()
    return js, css


def script_json(v) -> str:
    """JSON for a <script type="application/json"> element: no "<" at all (as compare.ts scriptJson)."""
    return json.dumps(v, separators=(",", ":"), ensure_ascii=False).replace("<", "\\u003c")


def title_of(model: dict) -> str:
    return "Comparison: " + ", ".join(dict.fromkeys(model["campaigns"]))


def render(model: dict, title: str = "") -> str:
    """compare.html: one self-contained page (no external file, font or script), the model as JSON and the view's
    renderer and stylesheet inline, the same page Mission Control's Download button saves (compare.ts pageHtml)."""
    js, css = view_files()
    title = title or title_of(model)
    return ('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
            'content="width=device-width,initial-scale=1"><title>%s</title><style>%s</style></head>'
            '<body class="cmpd-page"><main class="cmpd" id="cmpd"></main><script type="application/json" id="cmpd-model">'
            '%s</script><script type="module">%s\n%s</script></body></html>' % (escape(title), css, script_json(model), js,
                                                                              BOOT))


def unique_names(names: list, tiers: list) -> list:
    """D-206: a campaign is named by its name within its tier (the comparison groups by tier); only a true duplicate,
    the same campaign and tier given twice, gets a suffix: " (2)", " (3)" by its place among that tier's runs."""
    out, seen = [], {}
    for n, t in zip(names, tiers):
        k = (n, t)
        seen[k] = seen.get(k, 0) + 1
        out.append(n if seen[k] == 1 else "%s (%d)" % (n, seen[k]))
    return out


def write(paths: list, out_dir: str, title: str = "") -> tuple:
    docs = [load(p) for p in paths]
    names = unique_names([campaign_name(d, os.path.basename(os.path.normpath(p))) for d, p in zip(docs, paths)],
                         [tier_of(d) for d in docs])
    model = compare(docs, names)
    os.makedirs(out_dir, exist_ok=True)
    jp, hp = os.path.join(out_dir, FILE_JSON), os.path.join(out_dir, FILE_HTML)
    with open(jp, "w", encoding="utf-8") as f:
        json.dump(model, f, indent=1, sort_keys=True)
        f.write("\n")
    with open(hp, "w", encoding="utf-8") as f:
        f.write(render(model, title))
    return hp, jp


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="obench report --compare", description=__doc__.split("\n\n")[0])
    ap.add_argument("--compare", nargs="+", required=True, help="campaign-report.json files or merged report dirs")
    ap.add_argument("--out", required=True)
    ap.add_argument("--name", default="")
    a = ap.parse_args(argv)
    hp, jp = write(a.compare, a.out, a.name)
    print(hp)
    print(jp)
    return 0


if __name__ == "__main__":
    sys.exit(main())
