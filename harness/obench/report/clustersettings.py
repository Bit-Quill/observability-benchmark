# SPDX-License-Identifier: Apache-2.0
"""D-271: the OpenSearch cluster settings of the domain, as G-14 recorded them before every OS-OPT unit.

The benchmark sets no cluster setting (D-270). G-14 records the effective value and the source (`default`,
`persistent` or `transient`) of every key in obench.qualify.hooks.G14_TRACKED, and the entries the domain's answer
lacks. A run recorded before D-271 holds only the four keys of G14_SETTINGS (value and section): its other keys are
"not recorded".

  run_record(run_path)   one round run: {"recorded_by", "units", "settings", "absent_entries", "changed", "timed",
                         "read_from"}
                         (`timed`: the same readings at the start and end of the timed pass, D-269's
                         setup-capture-start/end.json, from D-271 on; None for a run before)
  cell(rec, key)         "value (source)", "absent in this build" or "not recorded"
  html(recs, concise)    the "OpenSearch cluster settings" table of one or more round runs
"""
from __future__ import annotations

import glob
import json
import os
from html import escape

from ..qualify.hooks import G14_SETTINGS, G14_TRACKED

# shown on every page and in every comparison, whatever their source (the owner's rulings, D-271)
ALWAYS = ("search.concurrent.max_slice_count", "analytics.query.distributed.qtf.min_saved_bytes",
          "analytics.query.distributed_engine")
NEW, OLD = "D-271", "before D-271"
ABSENT, NOT_RECORDED = "absent in this build", "not recorded"
SOURCES = {"defaults": "default"}            # a record before D-271 names the answer's section
# D-287: where the record comes from, per form (a run before D-271 read four settings into the old form's block)
READ_FROM = {NEW: "compat/g14.json `tracked` and `absent` (D-271)",
             OLD: "compat/g14.json `recorded` (G-14's form before D-271: the four settings it read, each with the "
                  "section of the answer it came from)"}
INTRO = ("The benchmark sets none of these settings (D-270): they are the domain's own, as gate G-14 read them before "
         "every OpenSearch unit (<code>GET _cluster/settings?include_defaults&amp;flat_settings</code>), each with its "
         "source: <code>default</code> (the build's own default), <code>persistent</code> or <code>transient</code> "
         "(set on the domain, by its owner or by an earlier run; the harness never resets a setting).")
# D-280: a page with a run before D-271 (whose tree may predate D-270) does not say that the benchmark set none
INTRO_OLD = INTRO.replace("The benchmark sets none of these settings (D-270): they are",
                          "From D-270 on the benchmark sets none of these settings, and a run before it can have set "
                          "one (see below); otherwise they are")


def _rj(p):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _one(rec: dict) -> tuple:
    """(kind, settings, absent entries) of one G-14 record."""
    if isinstance(rec.get("tracked"), dict):
        st = {k: {"value": v.get("value"), "source": v.get("source")} for k, v in rec["tracked"].items()
              if isinstance(v, dict)}
        return NEW, st, [str(x) for x in rec.get("absent") or []]
    st = {k: {"value": v.get("value"), "source": SOURCES.get(v.get("from"), v.get("from"))}
          for k, v in (rec.get("recorded") or {}).items() if isinstance(v, dict)}
    return OLD, st, []


def run_record(run_path) -> dict | None:
    """The cluster settings one round run recorded: those of its first OpenSearch unit with a G-14 record, every
    later unit's compared with it (`changed`: the keys whose reading differs in some unit; G-14 fails such a unit).
    None when the run has no G-14 record."""
    paths = sorted(glob.glob(os.path.join(str(run_path or ""), "r*-*-os", "a*", "compat", "g14.json")))
    first, changed, units, accepted = None, set(), 0, set()
    for p in paths:
        r = _rj(p)
        if not isinstance(r, dict):
            continue
        units += 1
        accepted |= {str(t).split(" changed ", 1)[0] for t in r.get("accepted") or []}     # D-421
        one = _one(r)
        if first is None:
            first = one + (os.path.relpath(p, str(run_path)).split(os.sep)[0],)
            continue
        a, b = first[1], one[1]
        changed |= {k for k in set(a) | set(b) if a.get(k) != b.get(k)}
    if first is None:
        return None
    kind, st, absent, unit = first
    for e in absent:                    # an exact name the answer lacks is a row of its own
        if not e.endswith("."):
            st.setdefault(e, {"absent": True})
    return {"recorded_by": kind, "units": units, "first_unit": unit, "settings": dict(sorted(st.items())),
            "absent_entries": absent, "changed": sorted(changed), "accepted": sorted(accepted & changed),
            "timed": timed_pass(run_path),
            "read_from": READ_FROM[kind]}


def timed_pass(run_path) -> dict | None:
    """D-271: {"start": settings, "end": settings} of the tracked cluster settings in D-269's setup readings (the
    newest attempt of the round's first TC-SER-02 / TC-SER-01 OpenSearch unit), each None when not taken; None when
    neither holds them (a run before D-271)."""
    out = {}
    for point, test in (("start", "TC-SER-02"), ("end", "TC-SER-01")):
        out[point] = None
        for p in sorted(glob.glob(os.path.join(str(run_path or ""), "r*-%s-os" % test, "a*", "setup-capture-%s.json"
                                               % point)), reverse=True):
            c = (((_rj(p) or {}).get("os") or {}).get("cluster") or {})
            if isinstance(c.get("tracked"), dict):
                st = {k: {"value": v.get("value"), "source": v.get("source")} for k, v in c["tracked"].items()
                      if isinstance(v, dict)}
                for e in c.get("absent") or []:
                    if not str(e).endswith("."):
                        st.setdefault(str(e), {"absent": True})
                out[point] = dict(sorted(st.items()))
                break
    return out if any(out.values()) else None


def value_text(v) -> str:
    return v if isinstance(v, str) else json.dumps(v, sort_keys=True)


def cell(rec, key: str) -> str:
    """One reading: "value (source)", "absent in this build" or "not recorded" (no record, or a record before D-271
    without this key)."""
    if not isinstance(rec, dict):
        return NOT_RECORDED
    s = (rec.get("settings") or {}).get(key)
    if isinstance(s, dict) and s.get("absent"):
        return ABSENT
    if isinstance(s, dict):
        return "%s (%s)" % (value_text(s.get("value")), s.get("source"))
    if rec.get("recorded_by") == NEW:          # every key a row names is a tracked one (keys_of)
        return ABSENT
    return NOT_RECORDED


def _timed_text(rec, key: str) -> str:
    """"" when the readings at the start and end of the timed pass equal G-14's (or were not taken), else
    "; timed pass start: X, end: Y"."""
    t = (rec or {}).get("timed") if isinstance(rec, dict) else None
    if not t:
        return ""
    g = cell(rec, key)
    sub = {p: cell({"recorded_by": NEW, "settings": t[p]}, key) if t.get(p) is not None else NOT_RECORDED
           for p in ("start", "end")}
    if all(v == g for v in sub.values()):
        return ""
    return "; timed pass start: %s, end: %s" % (sub["start"], sub["end"])


def keys_of(recs: dict, concise: bool = False) -> list:
    """The rows: ALWAYS first, then every other key any round recorded (concise: only those whose source is not
    `default` in some round)."""
    seen = set()
    for r in recs.values():
        for k, v in ((r or {}).get("settings") or {}).items():
            if not concise or (isinstance(v, dict) and not v.get("absent") and v.get("source") != "default"):
                seen.add(k)
    return list(ALWAYS) + sorted(seen - set(ALWAYS))


def html(recs: dict, concise: bool = False, title: str = "<h3>OpenSearch cluster settings</h3>") -> str:
    """The table of one or more round runs ({run id: run_record or None}); "" when there is no OpenSearch round."""
    if not recs:
        return ""
    rids = list(recs)
    keys = keys_of(recs, concise)
    head = "".join('<th style="overflow-wrap:anywhere">%s</th>' % escape(str(r)) for r in rids)
    rows, ndiff = [], 0
    for k in keys:
        cells = [cell(recs[r], k) + _timed_text(recs[r], k) for r in rids]
        diff = len(set(cells)) > 1 or any(k in ((recs[r] or {}).get("changed") or []) for r in rids)
        ndiff += diff
        rows.append('<tr%s><td style="overflow-wrap:anywhere"><code>%s</code></td>%s</tr>' % (
            ' class="bad"' if diff else "", escape(k), "".join('<td style="white-space:nowrap">%s</td>' % escape(c)
                                                             for c in cells)))
    notes = []
    old = [str(r) for r in rids if (recs[r] or {}).get("recorded_by") == OLD]
    if old:
        notes.append("%s recorded only the four settings G-14 read before D-271 (%s); every other key reads \"not "
                     "recorded\". Before D-270 prepare also sent <code>search.concurrent.max_slice_count: 8</code> "
                     "(persistent) to the domain (D-133), so a persistent 8 in such a run can be the benchmark's own "
                     "setting." % (escape(", ".join(old)), ", ".join(G14_SETTINGS)))
    none = [str(r) for r in rids if not recs[r]]
    if none:
        notes.append("%s %s no G-14 record." % (escape(", ".join(none)), "has" if len(none) == 1 else "have"))
    for r in rids:
        rec = recs[r] or {}
        pre = [e for e in rec.get("absent_entries") or [] if e.endswith(".")]
        if pre:
            notes.append("%s: no key of the domain's answer starts with %s." % (
                escape(str(r)), ", ".join("<code>%s</code>" % escape(e) for e in pre)))
        acc = [k for k in rec.get("changed") or [] if k in (rec.get("accepted") or [])]
        bad = [k for k in rec.get("changed") or [] if k not in acc]
        if bad:
            notes.append("<b>%s: %s changed between its units</b> (G-14 failed those units)." % (
                escape(str(r)), escape(", ".join(bad))))
        if acc:
            notes.append("<b>%s: %s changed between its units</b>: the managed service set it from false (default) "
                         "to true (persistent) on its own during the round. It only exempts dot-prefixed (system) "
                         "indices from the cluster shard-limit check when such an index is created or opened, so "
                         "G-14 records the change as accepted instead of failing a unit for it (D-421)." % (
                             escape(str(r)), escape(", ".join(acc))))
    tp = [str(r) for r in rids if (recs[r] or {}).get("timed")]
    if tp:
        notes.append("%s: the readings at the start and end of the timed pass (D-269, D-271; "
                     "<code>setup-capture-start.json</code> before the first TC-SER-02 execution, "
                     "<code>setup-capture-end.json</code> after TC-SER-01) are shown in a cell only where they differ "
                     "from G-14's." % escape(", ".join(tp)))
    nt = [str(r) for r in rids if recs[r] and not recs[r].get("timed")]
    if nt and not concise:
        notes.append("%s: no reading of these settings at the start and end of the timed pass (a run before D-271)."
                     % escape(", ".join(nt)))
    if len(rids) > 1 and ndiff:
        notes.append("A highlighted row differs between the rounds (%d)." % ndiff)
    if concise:
        notes.insert(0, "Shown: %s, and every key whose source is not <code>default</code>; the full table is in the "
                        "full report." % ", ".join("<code>%s</code>" % k for k in ALWAYS))
    # the setting name and the round id may break anywhere on a narrow screen; a reading stays on one line
    intro = INTRO_OLD if old else INTRO
    return (title + '<p class="note">%s</p>' % intro + '<table><tr><th>setting</th>%s</tr>%s</table>' % (
        head, "".join(rows)) + "".join('<p class="note">%s</p>' % n for n in notes))
