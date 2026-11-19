# SPDX-License-Identifier: Apache-2.0
"""Executors of the ClickStack addendum (D-124, plans/clickstack-S.yaml): unscored, on a kept stack whose round loaded
`<db>` (obench_rN). Every write goes to `<db>_cs`; `<db>` is only read.

  cs_setup    TC-CS-01  timezone and G-11 gates, the ClickStack tables (source DDL + D-124 substitutions) on every
                        node, the normalized SHOW CREATE TABLE diff, the per-node copy, G-03c
  cs_validate TC-CS-02  answers of cs_mat and cs_map against OS-OPT (catalog rules, the round's TC-VAL-01 literal
                        sets and windows) and against the round's own CH texts on <db>
  cs_serial   TC-CS-03  serial hot latency of three CH layouts in one session: obench, cs_mat, cs_map, cs_map,
                        cs_mat, obench, each pass with its own unique-text block (D-94); G-19 on <db>_cs first
  cs_storage  TC-CS-04  storage per table and per column of <db> and <db>_cs (system.parts, parts_columns)
"""
from __future__ import annotations

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

from .. import answers, render, stats
from ..backends.base import Result
from ..rundir import write_json
from . import copy as cpy
from . import ddl, overlay

PASS_ORDER = ("obench", "cs_mat", "cs_map", "cs_map", "cs_mat", "obench")
UTC_NAMES = ("UTC", "Etc/UTC", "Etc/Universal", "Universal", "Etc/Zulu", "Zulu")
COPY_RETRIES = 2


def _http(ctx):
    from ..backends.chhttp import ChHttp
    return ChHttp(ctx.env)


def _db(ctx) -> str:
    from ..env import names
    return names(ctx.env)["ch_database"]


def _setup_passed(ctx) -> tuple:
    r = ctx.result_of("TC-CS-01", "ch")
    if not r:
        return False, "TC-CS-01 has no result in this run"
    if r.get("status") != "ok":
        return False, "TC-CS-01 did not pass: %s" % (r.get("reason") or r.get("status"))
    return True, ""


# ------------------------------------------------------------------ TC-CS-01
def run_setup(ctx) -> dict:
    out = setup(_http(ctx), _db(ctx), ctx.env["ch"].get("cluster", "obench"), ctx.ad, ctx.params)
    return out


def tz_gate(h) -> dict:
    rows = {}
    for host in h.hosts:
        r = h.query("SELECT serverTimezone(), timezone()", host=host)["rows"][0]
        rows[host] = {"server": r[0], "session": r[1]}
    ok = all(v["server"] in UTC_NAMES and v["session"] in UTC_NAMES for v in rows.values())
    return {"gate": "TZ", "status": "pass" if ok else "fail", "nodes": rows,
            "detail": "" if ok else "a node's timezone is not UTC; the ClickStack DDL has DateTime64(9) without a zone"}


def g11(h, cs: str, created: dict) -> dict:
    """G-11 for the created tables: every table-level setting is Production tier on every node; no setting changed
    on a node is of another tier; the settings that gate index types are recorded (an index type that needed a
    non-Production setting would not have been created without it)."""
    bad, nodes = [], {}
    names = sorted({k for sc in created.values() for k in ddl.table_settings(sc)})
    inl = ", ".join("'%s'" % n for n in names) or "''"
    for host in h.hosts:
        mts = h.query("SELECT name, value, toString(tier) FROM system.merge_tree_settings WHERE name IN (%s)" % inl,
                      host=host)["rows"]
        chg = h.query("SELECT name, value, toString(tier) FROM system.settings WHERE changed", host=host)["rows"]
        gate = h.query("SELECT name, value, toString(tier), changed FROM system.settings WHERE name ILIKE "
                       "'%text_index%' OR name ILIKE '%full_text%' OR name ILIKE '%inverted%' ORDER BY name",
                       host=host)["rows"]
        idx = h.query("SELECT table, name, type, type_full FROM system.data_skipping_indices WHERE database = '%s' "
                      "ORDER BY table, name" % cs, host=host)["rows"]
        seen = {r[0] for r in mts}
        for n in names:
            if n not in seen:
                bad.append({"host": host, "name": n, "why": "not a MergeTree setting of this release"})
        for n, v, tier in mts:
            if tier != "Production":
                bad.append({"host": host, "name": n, "value": v, "tier": tier, "why": "table setting"})
        for n, v, tier in chg:
            if tier != "Production" or n.startswith(("allow_experimental_", "allow_beta_")):
                bad.append({"host": host, "name": n, "value": v, "tier": tier, "why": "changed setting"})
        for n, v, tier, changed in gate:
            if int(changed) and tier != "Production":
                bad.append({"host": host, "name": n, "value": v, "tier": tier, "why": "index-type setting changed"})
        nodes[host] = {"table_settings": mts, "changed_settings": chg, "index_type_settings": gate,
                       "index_types": sorted({r[2] for r in idx}), "indexes": len(idx)}
    return {"gate": "G-11", "status": "fail" if bad else "pass", "violations": bad, "nodes": nodes,
            "table_settings": names,
            "detail": "; ".join("%s %s (%s)" % (b["host"], b["name"], b["why"]) for b in bad[:6])}


def _drop(h, cs: str) -> None:
    if not ddl.is_ours(cs):
        raise ValueError("refusing to drop %s: not a ClickStack addendum database" % cs)
    for host in h.hosts:
        h.command("DROP DATABASE IF EXISTS %s SYNC" % cs, host=host, settings={"max_table_size_to_drop": 0})


def create_tables(h, cs: str, cluster: str) -> dict:
    """The tables on every node; -> {status, show_create: {table: text}, diffs, reason}."""
    show, per_host, diffs = {}, {}, {}
    for host in h.hosts:
        h.command("CREATE DATABASE IF NOT EXISTS %s" % cs, host=host)
        for sig in ddl.TABLES:
            try:
                h.command(ddl.local_ddl(cs, sig), host=host)
                h.command(ddl.dist_ddl(cs, sig, cluster), host=host)
            except Exception as e:  # noqa: BLE001  an element that fails to create stops the addendum, reported
                return {"status": "fail", "reason": "CREATE of %s on a node failed: %s" % (
                    ddl.TABLES[sig]["table"], str(e)[:1500]), "show_create": show, "diffs": diffs}
        for sig, t in ddl.TABLES.items():
            for name in (t["table"] + "_local", t["table"]):
                txt = h.query("SHOW CREATE TABLE %s.%s" % (cs, name), host=host)["rows"][0][0]
                per_host.setdefault(name, {})[host] = txt
    for sig, t in ddl.TABLES.items():
        name = t["table"] + "_local"
        texts = set(per_host[name].values())
        show[name] = sorted(texts)[0]
        show[t["table"]] = sorted(set(per_host[t["table"]].values()))[0]
        diffs[name] = ddl.diff(ddl.local_ddl(cs, sig), show[name])
        if len(texts) != 1:
            diffs[name].append({"kind": "nodes", "source": None, "server": "the nodes' statements differ"})
    bad = {k: v for k, v in diffs.items() if v}
    return {"status": "fail" if bad else "ok", "show_create": show, "diffs": diffs,
            "reason": "normalized SHOW CREATE TABLE differs from the source: %s" % json.dumps(bad)[:1500]
            if bad else ""}


def copy_node(h, host: str, db: str, cs: str, signal: str) -> list:
    """Every day partition of one node's table, one statement each; a failed or short partition is dropped from
    the ClickStack table and copied again (up to COPY_RETRIES times)."""
    src = ddl.TABLES[signal]["obench"]
    dst = ddl.TABLES[signal]["table"]
    out = []
    days = [r[0] for r in h.query(cpy.partitions_sql(db, src + "_local"), host=host)["rows"]]
    for day in days:
        want = int(h.query(cpy.day_count_sql(db, src, day), host=host)["rows"][0][0])
        rec = {"host": host, "signal": signal, "partition": day, "rows": want, "attempts": []}
        for k in range(COPY_RETRIES + 1):
            t0 = time.monotonic()
            err = None
            try:
                h.command(cpy.copy_sql(db, cs, signal, day), host=host, timeout_s=3600)
            except Exception as e:  # noqa: BLE001
                err = str(e)[:600]
            s = round(time.monotonic() - t0, 3)
            got = int(h.query(cpy.day_count_sql(cs, dst, day), host=host)["rows"][0][0])
            rec["attempts"].append({"seconds": s, "rows": got, "error": err})
            if err is None and got == want:
                break
            h.command(cpy.drop_partition_sql(cs, dst, day), host=host, settings={"max_partition_size_to_drop": 0})
        rec["ok"] = rec["attempts"][-1]["error"] is None and rec["attempts"][-1]["rows"] == want
        rec["seconds"] = rec["attempts"][-1]["seconds"]
        out.append(rec)
    return out


def g03c(h, db: str, cs: str) -> dict:
    out = {}
    for sig in ("logs", "spans"):
        a = h.query(cpy.g03c_sql(db, sig, "obench"), timeout_s=1800)
        b = h.query(cpy.g03c_sql(cs, sig, "cs"), timeout_s=1800)
        da, dbb = dict(zip(a["columns"], a["rows"][0])), dict(zip(b["columns"], b["rows"][0]))
        out[sig] = cpy.g03c_compare(sig, da, dbb)
        nodes = []
        for host in h.hosts:
            src, dst = ddl.TABLES[sig]["obench"], ddl.TABLES[sig]["table"]
            na = int(h.query("SELECT count() FROM %s.%s_local" % (db, src), host=host)["rows"][0][0])
            nb = int(h.query("SELECT count() FROM %s.%s_local" % (cs, dst), host=host)["rows"][0][0])
            nodes.append({"host": host, "obench": na, "cs": nb, "ok": na == nb})
        out[sig]["nodes"] = nodes
        if not all(n["ok"] for n in nodes):
            out[sig]["status"] = "fail"
    st = "pass" if all(v["status"] == "pass" for v in out.values()) else "fail"
    return {"gate": "G-03c", "status": st, "signals": out,
            "method": "count, sum(cityHash64(row)) over every stored canonical field and one checksum per placed "
                      "field, the obench table read from its columns, the ClickStack table from the columns each "
                      "field was placed in (UInt64 sums wrap around)"}


def setup(h, db: str, cluster: str, ad: str, params: dict | None = None, cs: str | None = None) -> dict:
    """TC-CS-01 on <db>: `cs` (default <db>_cs; a scratch <db>_csdev for development) is dropped and built again."""
    cs = cs or ddl.cs_database(db)
    if not ddl.is_ours(cs) or not cs.startswith(db + "_"):
        raise ValueError("%s is not a ClickStack database of %s" % (cs, db))
    t0 = time.time()
    out = {"status": "ok", "database": db, "cs_database": cs, "cluster": cluster,
           "source": {sig: dict(ddl.header(sig), sha256_text=ddl.source_sha256(sig), file="schemas/clickhouse/"
                                "clickstack/" + t["file"]) for sig, t in ddl.TABLES.items()},
           "substitutions": {sig: ddl.substitutions(cs, sig) for sig in ddl.TABLES},
           "normalize_rules": [r[0] for r in ddl.NORMALIZE] + ["a text index without GRANULARITY is written with "
                                                               "the type's default (GRANULARITY 100000000)"],
           "placement": {sig: [{"field": f, "placed": w} for f, _, _, w in cpy.PLACEMENT[sig]] for sig in cpy.PLACEMENT},
           "not_stored": {sig: [{"field": f, "why": w} for f, w in v] for sig, v in cpy.NOT_STORED.items()}}

    def fail(reason):
        out.update(status="fail", reason=reason, seconds=round(time.time() - t0, 1))
        write_json(os.path.join(ad, "clickstack-setup.json"), out)
        return out
    out["tz"] = tz_gate(h)
    if out["tz"]["status"] != "pass":
        return fail(out["tz"]["detail"])
    _drop(h, cs)                      # a fresh copy every attempt: the _cs tables are this addendum's own
    ct = create_tables(h, cs, cluster)
    out["tables"] = ct
    if ct["status"] != "ok":
        return fail(ct["reason"])
    out["g11"] = g11(h, cs, {k: v for k, v in ct["show_create"].items() if k.endswith("_local")})
    if out["g11"]["status"] != "pass":
        return fail("G-11: " + out["g11"]["detail"])
    tc = time.time()
    with ThreadPoolExecutor(max_workers=len(h.hosts)) as ex:
        per = list(ex.map(lambda host: [r for sig in ("logs", "spans") for r in copy_node(h, host, db, cs, sig)],
                          h.hosts))
    recs = [r for x in per for r in x]
    out["copy"] = {"label": "server-side copy time, not an ingest measurement", "wall_s": round(time.time() - tc, 1),
                   "partitions": recs,
                   "per_signal": {sig: {"rows": sum(r["rows"] for r in recs if r["signal"] == sig),
                                        "statement_s": round(sum(r["seconds"] for r in recs if r["signal"] == sig), 1),
                                        "retried": sum(1 for r in recs if r["signal"] == sig and len(r["attempts"]) > 1)}
                                  for sig in ("logs", "spans")}}
    if not all(r["ok"] for r in recs):
        return fail("copy: %d partition(s) not copied exactly" % sum(1 for r in recs if not r["ok"]))
    out["g03c"] = g03c(h, db, cs)
    if out["g03c"]["status"] != "pass":
        return fail("G-03c: the copy differs from the obench tables")
    out["seconds"] = round(time.time() - t0, 1)
    write_json(os.path.join(ad, "clickstack-setup.json"), out)
    return out


# ------------------------------------------------------------------ TC-CS-02
class _Projected:
    """A backend whose answers lose the columns ClickStack cannot return (row_id, observed_timestamp), so OS-OPT and
    obench answers are compared with the ClickStack ones on the same fields; identical texts are run once per unit
    (the same literal set is checked for both ClickStack layouts)."""

    def __init__(self, be):
        self.be, self.system, self.lang, self.cache = be, be.system, be.lang, {}

    def execute(self, text, *, timeout_s, query_id, capture=True, raw=False):
        if text in self.cache:
            return self.cache[text]
        kw = {"raw": True} if raw else {}           # D-130: only asked of backends that keep bodies
        r = self.be.execute(text, timeout_s=timeout_s, query_id=query_id, capture=True, **kw)
        cols = list(r.columns or [])
        keep = [i for i, c in enumerate(cols) if c not in overlay.DROPPED_OUTPUTS]
        if r.ok and len(keep) != len(cols):
            rows = [[row[i] for i in keep] for row in (r.rows or [])]
            r = Result(status=r.status, t_start_ns=r.t_start_ns, t_end_ns=r.t_end_ns, columns=[cols[i] for i in keep],
                       rows=rows, n_rows=r.n_rows, n_bytes=r.n_bytes, http_status=r.http_status, error=r.error,
                       server_query_id=r.server_query_id, raw=r.raw)
        self.cache[text] = r
        return r


def expand_macros(text: str, macros: dict) -> str:
    """The macros of a text expanded, its ${...} literals left (render.expand without the values)."""
    for _ in range(5):
        new = render.PLACEHOLDER.sub(lambda m: macros[m.group(1)] if m.group(1) in macros else m.group(0), text)
        if new == text:
            break
        text = new
    return text


def _as_ref_query(q_obench, q_cs):
    """A query whose "os" side is the obench CH text (its own macros expanded) and whose "ch" side is the ClickStack
    text: answers.check then compares the round's own CH answer with the ClickStack one, under the same rule."""
    import copy as _copy
    q = _copy.copy(q_cs)
    q.texts = dict(q_cs.texts)
    q.texts[("os", "ppl")] = expand_macros(q_obench.text("ch", "chsql"), q_obench.macros)
    return q


def check_layouts(cat, lay: dict, qids: list, os_be, ob_be, cs_be, rc, round_no: int, n_sets: int, block: str,
                  tmo: float, size_limit: int, unit: str, seq: list) -> dict:
    """{ref: {layout: [entry]}}: each literal set of each query, each ClickStack layout, checked against OS-OPT
    (ref "os"; a query the catalog marks unsupported on OS-OPT is listed, not run) and against the obench CH text on
    the round's database (ref "obench")."""
    entries = {"os": {l: [] for l in overlay.LAYOUTS}, "obench": {l: [] for l in overlay.LAYOUTS}}
    for qid in qids:
        qo = lay["obench"][qid]
        uns = cat.unsupported(qid)
        for i in range(n_sets):
            lit = render.literals(qo, round_no, i, "val", rc, block=block)
            for l in overlay.LAYOUTS:
                qc = lay[l][qid]
                if uns.get("os"):
                    entries["os"][l].append({"qid": qid, "literal_set": i, "outcome": "unsupported",
                                             "reason": "not run on OS-OPT: %s" % uns["os"][:200], "data": qc.data})
                elif os_be is not None:
                    e, _ = answers.check(qc, os_be, cs_be, lit, unit + ":" + l, i, tmo, size_limit, seq)
                    e["layout"] = l
                    entries["os"][l].append(e)
                e2, _ = answers.check(_as_ref_query(qo, qc), ob_be, cs_be, lit, unit + ":obench:" + l, i, tmo,
                                      10 ** 9, seq)
                e2["layout"] = l
                entries["obench"][l].append(e2)
    return entries


def run_validate(ctx) -> dict:
    ok, why = _setup_passed(ctx)
    if not ok:
        return {"status": "skipped", "reason": why}
    p = ctx.params
    db = _db(ctx)
    from ..backends.chhttp import ChBackend
    block = str(p.get("unique_block") or "TC-VAL-01")           # the round's TC-VAL-01 literal sets and windows
    n_sets = int(p.get("literal_sets", 3))
    entries = check_layouts(ctx.cat, overlay.layouts(ctx.cat), ctx.step.queries, _Projected(ctx.backend("os", "ppl")),
                            _Projected(ChBackend(ctx.env, database=db)), ChBackend(ctx.env, database=ddl.cs_database(db)),
                            ctx.rctx(), ctx.round, n_sets, block, float(p.get("timeout_s", 120)),
                            int(ctx.env.get("os_size_limit", 10000)), ctx.unit, ctx.seq)
    summary = {ref: {l: _summ(v) for l, v in d.items()} for ref, d in entries.items()}
    write_json(os.path.join(ctx.ad, "clickstack-validation.json"), {"entries": entries, "summary": summary,
                                                                    "literal_block": block, "literal_sets": n_sets})
    counts = {ref: {l: _counts(s) for l, s in d.items()} for ref, d in summary.items()}
    return {"status": "ok", "counts": counts, "literal_block": block, "literal_sets": n_sets,
            "queries": len(ctx.step.queries),
            "outcomes": {ref: {l: {q: s["outcome"] for q, s in d.items()} for l, d in v.items()}
                         for ref, v in summary.items()}}


def _summ(ents: list) -> dict:
    real = [e for e in ents if e.get("outcome") != "unsupported"]
    s = answers.summarize(real) if real else {}
    for e in ents:
        if e.get("outcome") == "unsupported":
            s[e["qid"]] = {"qid": e["qid"], "outcome": "unsupported", "reasons": [e["reason"]], "scored": False,
                           "sets": 0}
    return s


def _counts(s: dict) -> dict:
    out = {}
    for v in s.values():
        out[v["outcome"]] = out.get(v["outcome"], 0) + 1
    return out


# ------------------------------------------------------------------ TC-CS-03
# D-94 for the addendum: each pass has a unique-text block of its own. Its execution numbers lie after every number
# the catalog's blocks (params.yaml unique_texts) can give on the load, so no addendum text repeats a text the round
# ran, and params.yaml (the round's own windows) stays unchanged: u = region + rank * CS_SLOTS + block base + i.
CS_SLOTS_PER_PASS = 32


def cs_blocks(order) -> dict:
    out, seen = {}, {}
    for l in order:
        seen[l] = seen.get(l, 0) + 1
        out["TC-CS-03:%s:%d" % (l, seen[l])] = (len(out) * CS_SLOTS_PER_PASS, CS_SLOTS_PER_PASS)
    return out


def cs_index(qid: str, i: int, block: str, blocks: dict, rc) -> int:
    from ..render import RenderError, block_layout
    base, size = blocks[block]
    if not 0 <= i < size:
        raise RenderError("%s: iteration %d outside block %s (%d slots)" % (qid, i, block, size))
    _, slots = block_layout(rc.params)
    region = (max(rc.ranks.values()) + 1) * slots
    return region + rc.ranks[qid] * len(blocks) * CS_SLOTS_PER_PASS + base + i


def serial_pass_cs(ctx, be, cat, qids, p, rc, tag, blocks) -> dict:
    """The serial pass of drivers.common.serial_pass (warm-up executions, then hot iterations up to max_iter or
    max_s, at least min_iter), its windows numbered in the addendum's own block `tag`."""
    from ..drivers.common import execute_one, ordered
    warm, mn, mx = int(p.get("warmup", 10)), int(p.get("min_iter", 5)), int(p.get("max_iter", 20))
    if warm + mx > CS_SLOTS_PER_PASS:
        raise ValueError("warmup + max_iter %d exceed the %d slots of a pass" % (warm + mx, CS_SLOTS_PER_PASS))
    if getattr(ctx, "live", None) is not None:
        ctx.live.add_planned(len(qids) * (warm + mx))
    max_ns = int(ctx.scale(p.get("max_s", 120)) * 1e9)
    tmo = float(p.get("timeout_s", 60))
    out = {}

    def lit(q, i):
        return render.literals(q, ctx.round, i, "hot", rc, shift_index=cs_index(q.id, i, tag, blocks, rc))
    for qid in ordered(ctx, qids, bool(p.get("shuffle", True)), tag):
        q = cat.get(qid)
        w, hot, errs = [], [], 0
        for i in range(warm):
            r = execute_one(ctx, be, q, lit(q, i), "warmup", i, tmo, step=tag)
            w.append(r.latency_ms if r.ok else None)
        t0 = ctx.clock.now_ns()
        i = 0
        while i < mx and (i < mn or ctx.clock.now_ns() - t0 < max_ns):
            r = execute_one(ctx, be, q, lit(q, warm + i), "hot", warm + i, tmo, step=tag)
            if r.ok:
                hot.append(r.latency_ms)
            else:
                errs += 1
            i += 1
        out[qid] = {"warmup": w, "hot": hot, "errors": errs, "summary": stats.summary(hot)}
    return out


def run_serial(ctx) -> dict:
    ok, why = _setup_passed(ctx)
    if not ok:
        return {"status": "skipped", "reason": why}
    from .. import textidx
    from ..backends.chhttp import ChBackend
    p = ctx.params
    db = _db(ctx)
    cs = ddl.cs_database(db)
    lay = overlay.layouts(ctx.cat)
    rc = ctx.rctx()
    bes = {"obench": ChBackend(ctx.env, database=db), "cs": ChBackend(ctx.env, database=cs)}
    # G-19 on the ClickStack tables: every full-text text of both layouts reads idx_lower_body on otel_logs_local
    g19 = {l: textidx.check(bes["cs"], overlay.LayoutCatalog(ctx.cat, lay[l]), ctx.step.queries, rc)
           for l in overlay.LAYOUTS}
    write_json(os.path.join(ctx.ad, "compat", "g19-text-index-cs.json"), g19)
    if any(v["status"] == "fail" for v in g19.values()):
        raise textidx.TextIndexNotUsed("G-19 (D-88) on %s: %s" % (cs, "; ".join(
            v["detail"] for v in g19.values() if v["status"] == "fail")))
    order = list(p.get("passes") or PASS_ORDER)
    blocks = cs_blocks(order)
    passes, seen = [], {}
    for l in order:
        seen[l] = seen.get(l, 0) + 1
        tag = "TC-CS-03:%s:%d" % (l, seen[l])
        res = serial_pass_cs(ctx, bes["obench" if l == "obench" else "cs"], overlay.LayoutCatalog(ctx.cat, lay[l]),
                             ctx.step.queries, p, rc, tag, blocks)
        passes.append({"layout": l, "pass": seen[l], "tag": tag, "queries": res})
    per = {}
    for l in overlay.ALL_LAYOUTS:
        per[l] = {}
        for qid in ctx.step.queries:
            hot = [x for ps in passes if ps["layout"] == l for x in (ps["queries"].get(qid) or {}).get("hot", [])]
            per[l][qid] = {"median_ms": stats.summary(hot).get("p50") if hot else None, "n": len(hot),
                           "errors": sum((ps["queries"].get(qid) or {}).get("errors", 0) for ps in passes
                                         if ps["layout"] == l)}
    return {"status": "ok", "order": order, "passes": passes, "per_layout": per,
            "g19": {l: v["status"] for l, v in g19.items()}, "database": {"obench": db, "cs": cs},
            "unique_texts": "addendum blocks after the catalog's region (D-124): %s" % ", ".join(blocks)}


# ------------------------------------------------------------------ TC-CS-04
def run_storage(ctx) -> dict:
    h = _http(ctx)
    db = _db(ctx)
    cs = ddl.cs_database(db)
    cl = ctx.env["ch"].get("cluster", "obench")
    out = {"status": "ok", "databases": {"obench": db, "cs": cs}, "tables": [], "columns": [], "indexes": []}
    for d in (db, cs):
        out["tables"] += _rows(h.query(
            "SELECT database, table, count() AS parts, sum(rows) AS rows, sum(bytes_on_disk) AS bytes_on_disk, "
            "sum(data_compressed_bytes) AS compressed, sum(data_uncompressed_bytes) AS uncompressed, "
            "sum(primary_key_bytes_in_memory) AS pk_bytes, sum(marks_bytes) AS marks_bytes "
            "FROM clusterAllReplicas(%s, system.parts) WHERE database = '%s' AND active "
            "GROUP BY database, table ORDER BY table" % (cl, d), timeout_s=600))
        out["columns"] += _rows(h.query(
            "SELECT database, table, column, any(type) AS type, sum(column_data_compressed_bytes) AS compressed, "
            "sum(column_data_uncompressed_bytes) AS uncompressed, sum(column_marks_bytes) AS marks "
            "FROM clusterAllReplicas(%s, system.parts_columns) WHERE database = '%s' AND active "
            "GROUP BY database, table, column ORDER BY table, compressed DESC" % (cl, d), timeout_s=600))
        out["indexes"] += _rows(h.query(
            "SELECT database, table, name, any(type_full) AS type, sum(data_compressed_bytes) AS compressed, "
            "sum(data_uncompressed_bytes) AS uncompressed, sum(marks_bytes) AS marks "
            "FROM clusterAllReplicas(%s, system.data_skipping_indices) WHERE database = '%s' "
            "GROUP BY database, table, name ORDER BY table, name" % (cl, d), timeout_s=600))
    write_json(os.path.join(ctx.ad, "clickstack-storage.json"), out)
    return out


def _rows(r) -> list:
    return [dict(zip(r["columns"], row)) for row in r["rows"]]
