# SPDX-License-Identifier: Apache-2.0
"""TC-STO-01 in the reports: one table per round of the tier (Parquet, ClickHouse uncompressed column data,
ClickHouse on disk and its secondary (text) indexes, OS-OPT live segments and its store on disk (D-460), OS-OPT /
ClickHouse; columns logs, spans,
total, bytes per row), the copies the bytes hold, when the reading was taken and whether the targets had settled,
the cross-checks and the errors. Exact bytes in the JSON (`summary`), decimal GB in the views. The same function
feeds the full report (campaign_tests.sec_storage, the per-round report) and the concise view, so both show the
same values."""
from __future__ import annotations

from html import escape

from ..loaders.sizes import os_counted_bytes

TGTS = ("logs", "spans")
W1_TGTS = TGTS


def targets_of(ot: dict, ct: dict) -> tuple:
    """D-309: the targets a round's storage table shows: `w2` when either system read the W2 table, else W1's."""
    return ("w2",) if "w2" in (ot or {}) or "w2" in (ct or {}) else W1_TGTS
ROWS = (("parquet", "Parquet (the dataset files)"),
        ("ch_uncompressed", "CH column data, uncompressed"),
        ("ch_disk", "CH on disk"),
        ("ch_secondary", "of which secondary (text) indexes"),
        ("os_disk", "OS-OPT live segments"),
        ("os_store", "OS-OPT store on disk, with files no live segment uses"),
        ("os_vs_ch", "OS-OPT / CH (live segments / active parts)"))
RAW_JSON = "Raw JSON size: not measured (no exact source)."


def _sum(vals):
    vals = list(vals)
    return sum(vals) if vals and all(isinstance(v, (int, float)) for v in vals) else None


def _ratio(a, b):
    return a / b if isinstance(a, (int, float)) and isinstance(b, (int, float)) and b else None


def summarize(units: list) -> dict:
    """{round: summary} from the TC-STO-01 units ([{system, round, status, result}]); a CH unit is any system but os
    (ClickStack `cs` or the exporter `ch`; the plan runs one of them)."""
    by = {}
    for u in units:
        r = (u.get("result") or {})
        if not r.get("targets") or r.get("checks") is None:      # a record before D-295 keeps its own table
            continue
        k = "os" if u.get("system") == "os" else "ch"
        by.setdefault(str(u.get("round")), {})[k] = (u, r)
    return {rnd: _one(d) for rnd, d in sorted(by.items(), key=lambda x: int(x[0]) if x[0].isdigit() else 0)}


def _one(d: dict) -> dict:
    os_u, os_r = d.get("os") or ({}, {})
    ch_u, ch_r = d.get("ch") or ({}, {})
    ot, ct = os_r.get("targets") or {}, ch_r.get("targets") or {}
    ds = os_r.get("dataset") or ch_r.get("dataset") or {}
    TGTS = targets_of(ot, ct)             # D-309: the W2 table in a W2 round, logs and spans otherwise
    b = {"parquet": {t: (ds.get(t) or {}).get("manifest_bytes") for t in TGTS},
         "ch_uncompressed": {t: (ct.get(t) or {}).get("data_uncompressed_bytes") for t in TGTS},
         "ch_disk": {t: (ct.get(t) or {}).get("bytes") for t in TGTS},
         "ch_secondary": {t: (ct.get(t) or {}).get("secondary_indices_compressed_bytes") for t in TGTS},
         # D-460: OS-OPT is counted by its live segments, as ClickHouse by its active parts; the store is shown too
         "os_disk": {t: os_counted_bytes(ot[t]) if t in ot else None for t in TGTS},
         "os_store": {t: (ot.get(t) or {}).get("store_bytes") for t in TGTS}}
    rows = {"parquet": {t: (ds.get(t) or {}).get("manifest_rows") for t in TGTS},
            "os": {t: (ot.get(t) or {}).get("rows") for t in TGTS},
            "ch": {t: (ct.get(t) or {}).get("rows") for t in TGTS}}
    for k in b:
        b[k] = {t: b[k].get(t) for t in TGTS if t in (ot if k.startswith("os") else ct if k.startswith("ch") else ds)}
        b[k]["total"] = _sum(b[k][t] for t in TGTS if t in b[k]) if all(t in b[k] for t in TGTS) else None
    rk = {"parquet": "parquet", "ch_uncompressed": "ch", "ch_disk": "ch", "ch_secondary": "ch", "os_disk": "os",
          "os_store": "os"}
    bpr = {}
    for k, v in b.items():
        rr = rows[rk[k]]
        bpr[k] = {t: _ratio(v.get(t), rr.get(t)) for t in TGTS if t in v}
        bpr[k]["total"] = _ratio(v.get("total"), _sum(rr.get(t) for t in TGTS))
    b["os_vs_ch"] = {t: _ratio(b["os_disk"].get(t), b["ch_disk"].get(t)) for t in TGTS + ("total",)}
    bpr["os_vs_ch"] = {t: _ratio(bpr["os_disk"].get(t), bpr["ch_disk"].get(t)) for t in TGTS + ("total",)}
    ratios = {"os_vs_ch": b["os_vs_ch"],
              "os_vs_parquet": {t: _ratio(b["os_disk"].get(t), b["parquet"].get(t)) for t in TGTS + ("total",)},
              "ch_vs_parquet": {t: _ratio(b["ch_disk"].get(t), b["parquet"].get(t)) for t in TGTS + ("total",)},
              "ch_uncompressed_vs_compressed": {t: _ratio((ct.get(t) or {}).get("data_uncompressed_bytes"),
                                                          (ct.get(t) or {}).get("data_compressed_bytes")) for t in TGTS},
              "ch_secondary_share_of_disk": {t: _ratio(b["ch_secondary"].get(t), b["ch_disk"].get(t))
                                             for t in TGTS + ("total",)}}
    reps = sorted({(ot.get(t) or {}).get("rep") for t in ot} - {None})
    cl = ch_r.get("cluster") or {}
    read = {}
    for k, (u, r) in (("os", (os_u, os_r)), ("ch", (ch_u, ch_r))):
        if not r:
            continue
        tg = r.get("targets") or {}
        read[k] = {"system": u.get("system"), "read_at": r.get("read_at"), "status": u.get("status") or r.get("status"),
                   "targets": {t: {"settled": v.get("settled"), "settle_wait_s": v.get("settle_wait_s"),
                                   "settle_note": v.get("settle_note"),
                                   **({"merges_current": (v.get("stats") or {}).get("merges_current"),
                                       "segments": (v.get("stats") or {}).get("segments_count")} if k == "os"
                                      else {"active_parts": v.get("parts")})} for t, v in tg.items()}}
    checks = [dict(c, system=k) for k, r in (("os", os_r), ("ch", ch_r)) for c in r.get("checks") or []]
    errs = []
    for k, (u, r) in (("os", (os_u, os_r)), ("ch", (ch_u, ch_r))):
        errs += ["%s: %s" % ("OS-OPT" if k == "os" else "CH", e) for e in r.get("errors") or []]
    errs += ["%s check failed: %s (%s): %s against %s" % ("OS-OPT" if c["system"] == "os" else "CH", c["check"],
                                                          c["target"], c.get("a"), c.get("b"))
             for c in checks if not c.get("pass")]
    dom = os_r.get("domain") or {}
    # D-383: the compression each reading recorded (none before D-383, so older summaries are unchanged)
    comp = {k: {t: v["compression"] for t, v in (tg or {}).items() if v.get("compression")}
            for k, tg in (("os", ot), ("ch", ct))}
    comp = {k: v for k, v in comp.items() if v}
    return {**({"compression": comp} if comp else {}), "bytes": b, "rows": rows, "bytes_per_row": bpr, "ratios": ratios,
            "copies": {"os_replicas": reps[0] if len(reps) == 1 else reps or None,
                       "ch_shards": cl.get("shards"), "ch_replicas_per_shard": cl.get("replicas_per_shard")},
            "read": read, "checks": checks, "errors": list(dict.fromkeys(errs)),
            "domain": {k: dom.get(k) for k in ("allocation_disk_indices_sum", "all_indices_store_sum",
                                                "other_indices", "remote_storage_used")} if dom else None,
            "raw_json": RAW_JSON, **({"targets": list(TGTS)} if TGTS != W1_TGTS else {})}


def _gb(v):
    return "%.2f GB" % (v / 1e9) if isinstance(v, (int, float)) else "n/a"


def _x(v):
    return "%.2f" % v if isinstance(v, (int, float)) else "n/a"


def _bpr(v):
    return "%.1f B/row" % v if isinstance(v, (int, float)) else "n/a"


def _read_line(s: dict) -> str:
    out = []
    for k, d in sorted((s.get("read") or {}).items()):
        tg = []
        for t, v in sorted((d.get("targets") or {}).items()):
            st = ("settled after a wait of %s s" % _x(v.get("settle_wait_s")) if v.get("settled")
                  else (v.get("settle_note") or "settled state not recorded"))
            at = ("%s merges running, %s segments" % (v.get("merges_current"), v.get("segments")) if k == "os"
                  else "%s active parts" % v.get("active_parts"))
            tg.append("%s %s (%s at the reading)" % (t, st, at))
        out.append("%s read at %s: %s." % ("OS-OPT" if k == "os" else "CH", d.get("read_at") or "an unrecorded time",
                                          "; ".join(tg)))
    return " ".join(out)


def compression_line(s: dict, mode=None) -> str:
    """D-383: "Compression as read: ..." for a round whose readings recorded it, "" otherwise (runs before D-383).
    D-417: on a general-engine domain (`mode` GENERAL; None: the mode being rendered) an index has no Parquet data, so
    its part names only index.codec as read."""
    from ..systems import is_general, os_names
    comp = s.get("compression") or {}
    parts = []
    for t, c in sorted((comp.get("os") or {}).items()):
        if not c or c.get("error"):
            continue
        kind = (c.get("index.parquet.compression_type") or {}).get("value")
        level = (c.get("index.parquet.compression_level") or {}).get("value")
        codec = (c.get("index.codec") or {}).get("value")
        if is_general(mode):
            parts.append("%s %s: index.codec %s" % (os_names(mode)[0], t, codec or "not set"))
            continue
        parts.append("OS-OPT %s: Parquet %s%s%s" % (t, kind or "not set", " level %s" % level if level else "",
                                                    ", index.codec %s" % codec if codec else ""))
    for t, c in sorted((comp.get("ch") or {}).items()):
        cols = (c or {}).get("columns")
        if not cols:
            continue
        parts.append("CH %s: %s" % (t, ", ".join("%d column%s %s" % (n, "" if n == 1 else "s",
                                                                       "default codec (LZ4)" if k == "default" else k)
                                                  for k, n in sorted(cols.items()))))
    return ("Compression as read with the sizes: " + "; ".join(parts) + ".") if parts else ""


def html(summary: dict, table, tier: str | None = None, cls: str = "note", mark=None) -> str:
    """Every round's storage table, copies, reading time and settled state, cross-checks and errors. `mark(round)`
    -> the D-179 merges-failed marker of the round's OS-OPT figures ("" when none)."""
    out = []
    for rnd, s in summary.items():
        b, bpr = s["bytes"], s["bytes_per_row"]
        TGTS = tuple(s.get("targets") or W1_TGTS)       # D-309: the round's targets (W2: one table)
        rws = []
        for k, lab in ROWS:
            if k == "os_vs_ch":                   # a ratio, written "N x" so the column reads as the GB above it
                rws.append([escape(lab)] + ["%s x" % _x(b[k].get(t)) if b[k].get(t) is not None else "n/a"
                                            for t in TGTS + ("total",)]
                           + ["%s x" % _x(bpr[k].get("total")) if bpr[k].get("total") is not None else "n/a"])
            else:
                rws.append([escape(lab)] + [_gb(b[k].get(t)) for t in TGTS + ("total",)] + [_bpr(bpr[k].get("total"))])
        r = s["ratios"]
        rat = [["OS-OPT live segments / Parquet"] + [_x(r["os_vs_parquet"].get(t)) for t in TGTS + ("total",)],
               ["CH on disk / Parquet"] + [_x(r["ch_vs_parquet"].get(t)) for t in TGTS + ("total",)],
               ["CH uncompressed / compressed column data"] + [_x(r["ch_uncompressed_vs_compressed"].get(t))
                                                               for t in TGTS] + [""],
               ["CH secondary (text) indexes / CH on disk"] + [_x(r["ch_secondary_share_of_disk"].get(t))
                                                               for t in TGTS + ("total",)]]
        bp = [["Parquet"] + [_bpr(bpr["parquet"].get(t)) for t in TGTS],
              ["CH on disk"] + [_bpr(bpr["ch_disk"].get(t)) for t in TGTS],
              ["OS-OPT live segments"] + [_bpr(bpr["os_disk"].get(t)) for t in TGTS]]
        c = s["copies"]
        copies = ("Copies the bytes hold (every size counts every copy): OS-OPT: %s replica%s per primary shard; "
                  "CH: %s shard%s with %s replica%s each." % (
                      c.get("os_replicas"), "" if c.get("os_replicas") == 1 else "s", c.get("ch_shards"),
                      "" if c.get("ch_shards") == 1 else "s", c.get("ch_replicas_per_shard"),
                      "" if c.get("ch_replicas_per_shard") == 1 else "s"))
        rows_l = "Rows: Parquet: %s; OS-OPT: %s; CH: %s." % tuple(
            " / ".join("%s %s" % (t, "{:,}".format(v) if isinstance(v, int) else "n/a")
                       for t, v in ((t, s["rows"][k].get(t)) for t in TGTS)) for k in ("parquet", "os", "ch"))
        chk = [[escape("OS-OPT" if x["system"] == "os" else "CH"), escape(str(x["target"])), escape(x["check"]),
                escape("{:,}".format(x["a"]) if isinstance(x.get("a"), int) else str(x.get("a"))),
                escape("{:,}".format(x["b"]) if isinstance(x.get("b"), int) else str(x.get("b"))),
                ('<span class="ok">pass</span>' if x.get("pass") else '<span class="bad">fail</span>')
                + (escape(" (tolerance %s B)" % "{:,}".format(x["tolerance"])) if x.get("tolerance") else "")]
               for x in s["checks"]]
        dom = s.get("domain") or {}
        rs = dom.get("remote_storage_used") or {}
        dl = ""
        if dom:
            oth = dom.get("other_indices") or {}
            dl = ("<p class=\"%s\">OS-OPT domain: _cat/allocation disk.indices over the data nodes %s; store of every "
                  "index on the domain %s (%d other than the benchmark's: %s). CloudWatch RemoteStorageUsedSpace "
                  "(domain-level, in no ratio): %s.</p>" % (
                      cls, escape("{:,} B".format(dom["allocation_disk_indices_sum"]) if isinstance(
                          dom.get("allocation_disk_indices_sum"), int) else "n/a"),
                      escape("{:,} B".format(dom["all_indices_store_sum"]) if isinstance(
                          dom.get("all_indices_store_sum"), int) else "n/a"), len(oth),
                      escape(", ".join("%s %s B" % (k, "{:,}".format(v) if isinstance(v, int) else v)
                                       for k, v in sorted(oth.items())) or "none"),
                      escape("%s %s at %s" % (rs.get("value"), rs.get("unit") or "", rs.get("time"))
                             if rs.get("value") is not None else str(rs.get("note") or "not read"))))
        err = ""
        if s.get("errors"):
            err = ('<div class="warn"><b>Errors</b><ul>%s</ul></div>'
                   % "".join("<li>%s</li>" % escape(e) for e in s["errors"]))
        out.append("<h4>%sround %s%s</h4>" % (("Tier %s, " % escape(tier)) if tier else "", escape(str(rnd)),
                                             (mark(rnd) if mark else ""))
                   + err + table([""] + list(TGTS) + ["total", "bytes per row"], rws)
                   + "<p class=\"%s\">%s %s %s</p>" % (cls, escape(copies), escape(rows_l), escape(RAW_JSON))
                   + "<p class=\"%s\">%s</p>" % (cls, escape(_read_line(s)))
                   + ("<p class=\"%s\">%s</p>" % (cls, escape(compression_line(s))) if compression_line(s) else "")
                   + table(["ratio"] + list(TGTS) + ["total"], rat) + table(["bytes per row"] + list(TGTS), bp)
                   + dl + "<details><summary>Cross-checks (%d, %d failed)</summary>%s</details>" % (
                       len(chk), sum(1 for x in s["checks"] if not x.get("pass")),
                       table(["system", "target", "check", "value", "against", "result"], chk)))
    return "".join(out)


def errors(summary: dict) -> list:
    """Every error of every round: ["round N: ..."]."""
    return ["round %s: %s" % (r, e) for r, s in (summary or {}).items() for e in s.get("errors") or []]
