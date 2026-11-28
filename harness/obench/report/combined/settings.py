# SPDX-License-Identifier: Apache-2.0
"""OpenSearch cluster settings across the runs of the combined summary (D-406).

Each run records its domain's tracked cluster settings before and after its timed tests (G-14; the merged report's
`systems.os_cluster_settings`). A setting differs between runs when its value or its source (persistent, transient,
default) is not the same in every run. Differing settings in the `search.` namespace change how a search runs: they
split the runs into configurations, and the headline uses the runs at the reference configuration (the most common
one; on a tie, the one with more settings at their default). Every other differing setting is named on the page with
its runs, without a split. With no differing setting, every run is at the reference configuration.

With --live the full persistent and transient settings of every domain (and their defaults) are compared too: a
setting set explicitly on some domains only, and whether its effective value (transient, else persistent, else the
default) differs.
"""
from __future__ import annotations

from collections import Counter

SPLIT_PREFIX = "search."
# readable names of settings the page explains: (name in prose, key in data-k, column header)
NAMES = {"search.concurrent.max_slice_count": ("slice count", "slice", "Slices")}


def name_of(k):
    return NAMES.get(k, ("<code>%s</code>" % k, "set|" + k, "<code>%s</code>" % k))


def tracked(job):
    """{setting: (value, source)} at the start of the timed tests, and the settings that moved during them."""
    c = job.get("os_settings") or {}
    t = c.get("timed") or {}
    start, end = t.get("start") or {}, t.get("end") or {}
    s = {k: (str(v.get("value")), v.get("source")) for k, v in start.items()}
    moved = sorted(k for k, v in end.items() if (str(v.get("value")), v.get("source")) != s.get(k))
    return s, moved, list(c.get("changed") or [])


def analyse(jobs):
    """F: per[(wl, label)] = {s, moved, changed, upd, sw}; diff (split first), split, ref, dflt, tag, tracked."""
    per = {}
    for j in jobs:
        s, moved, changed = tracked(j)
        osh = ((j.get("hw") or {}).get("os") or {})
        per[(j["wl"], j["label"])] = {"s": s, "moved": moved, "changed": changed,
                                      "records": j.get("n_os_settings_records"),
                                      "upd": osh.get("service_software_updates") or [],
                                      "sw": (osh.get("service_software") or {}).get("CurrentVersion")}
    runs = list(per)
    keys = sorted(set().union(*[set(v["s"]) for v in per.values()])) if per else []
    diff = [k for k in keys if len({per[r]["s"].get(k) for r in runs}) > 1]
    split = [k for k in diff if k.startswith(SPLIT_PREFIX)]
    diff = split + [k for k in diff if k not in split]
    combos = Counter(tuple(per[r]["s"].get(k) for k in split) for r in runs)
    ref = max(combos, key=lambda c: (combos[c], sum(1 for x in c if x and x[1] == "default"))) if combos else ()
    dflt = {r: tuple(per[r]["s"].get(k) for k in split) == ref for r in runs}
    tag = {r: "" if dflt[r] else ", ".join("%s %s" % (_plain(name_of(k)[0]), per[r]["s"].get(k, ("?",))[0])
                                           for k in split if per[r]["s"].get(k) != ref[split.index(k)])
           for r in runs}
    return {"per": per, "runs": runs, "keys": keys, "diff": diff, "split": split, "ref": ref, "dflt": dflt,
            "tag": tag, "tracked": sorted({len(v["s"]) for v in per.values()}),
            "explicit": sorted(k for k in keys if all(per[r]["s"].get(k, (None, "default"))[1] != "default"
                                                      for r in runs) and k not in diff)}


def _plain(s):
    return s.replace("<code>", "").replace("</code>", "")


def ref_phrase(F):
    """'OpenSearch's default slice count (2)' / 'slice count 16': the reference configuration in words."""
    out = []
    for k, (v, src) in zip(F["split"], F["ref"]):
        nm = _plain(name_of(k)[0])
        out.append(("OpenSearch's default %s (%s)" % (nm, v)) if src == "default" else "%s %s" % (nm, v))
    return " and ".join(out)


def ref_plain(F, of=False):
    """'slice count 2' (of=False) or 'the default slice count of 2' (of=True): the reference configuration."""
    out = []
    for k, (v, src) in zip(F["split"], F["ref"]):
        nm = _plain(name_of(k)[0])
        out.append(("the %s%s of %s" % ("default " if src == "default" else "", nm, v)) if of else "%s %s" % (nm, v))
    return " and ".join(out)


def values_on(F, ra, rb):
    """'slice count is 16 on A and 2 on B': the split settings of two runs."""
    pa, pb = F["per"][ra]["s"], F["per"][rb]["s"]
    return " and ".join("%s is %s on A and %s on B" % (_plain(name_of(k)[0]), pa.get(k, ("?",))[0],
                                                         pb.get(k, ("?",))[0]) for k in F["split"])


def alt_with(F, r):
    """'the slice count set to 16': how a run differs from the reference."""
    p = F["per"][r]["s"]
    return " and ".join("the %s set to %s" % (_plain(name_of(k)[0]), p.get(k, ("?",))[0]) for k in F["split"]
                        if p.get(k) != F["ref"][F["split"].index(k)])


def alt_at(F, r):
    p = F["per"][r]["s"]
    return " and ".join("the %s at %s" % (_plain(name_of(k)[0]), p.get(k, ("?",))[0]) for k in F["split"]
                        if p.get(k) != F["ref"][F["split"].index(k)])


def effective(d, k, run=None):
    """transient, else persistent, else the default the read returned, else (a setting the read's defaults do not
    list) the value the run itself recorded."""
    return ((d.get("transient") or {}).get(k) or (d.get("persistent") or {}).get(k) or
            (d.get("defaults") or {}).get(k) or ((run or {}).get(k) or (None,))[0])


def live_compare(F, jobs, live):
    """The full read of every domain's cluster settings (--live): explicit settings that are not the same on every
    domain, with each domain's effective value, and how the tracked settings read now against the runs."""
    rs = {"%s|%s" % (j["wl"], j["label"]): j for j in jobs}
    doms = {}
    for key, x in (live or {}).items():
        s = x.get("settings") or {}
        if s.get("code") == 200 and key in rs:
            doms.setdefault(x.get("domain") or key, (key, s))
    exp = {}
    for kind in ("persistent", "transient"):
        for k in sorted(set().union(*[set((s.get(kind) or {})) for _, s in doms.values()]) if doms else []):
            vals = {d: (s.get(kind) or {}).get(k) for d, (_, s) in doms.items()}
            if len(set(map(str, vals.values()))) > 1:
                exp.setdefault(k, {})[kind] = vals
    rows = []
    rec = {d: F["per"].get(tuple(rk.split("|", 1)), {}).get("s") for d, (rk, _) in doms.items()}
    for k, kinds in exp.items():
        eff = {d: effective(s, k, rec[d]) for d, (_, s) in doms.items()}
        set_on = sorted(d for d in doms if any((kinds.get(kd) or {}).get(d) is not None for kd in kinds))
        rows.append({"key": k, "kinds": sorted(kinds), "set_on": set_on,
                     "set_runs": [doms[d][0] for d in set_on],
                     "values": sorted({str(v) for kd in kinds.values() for v in kd.values() if v is not None}),
                     "effective": eff, "same_effective": len(set(map(str, eff.values()))) == 1})
    now = {}
    for key, (rk, s) in ((d, v) for d, v in doms.items()):
        r = tuple(rk.split("|", 1))
        for k in F["keys"]:
            v = effective(s, k)
            src = ("transient" if k in (s.get("transient") or {}) else "persistent"
                   if k in (s.get("persistent") or {}) else "default")
            if v is not None and r in F["per"] and (str(v), src) != F["per"][r]["s"].get(k):
                now.setdefault(rk, {})[k] = {"run": F["per"][r]["s"].get(k), "now": (str(v), src)}
    return {"domains": len(doms), "read": sorted(doms), "rows": rows, "now": now,
            "unread": sorted(k for k in rs if k not in {v[0] for v in doms.values()})}
