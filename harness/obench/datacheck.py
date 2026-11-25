# SPDX-License-Identifier: Apache-2.0
"""D-294: the data check of a run that reads indexes and tables it does not load.

A round's load (TC-ING-01) ends with the row check (G-03, obench.rowcheck), so a run that loads proves its data
before any query. A run without a load step for a round (a plan without TC-ING-01, `--reuse-load`) reads what an
earlier run left under the round's fixed names, so before its first unit it reads, read-only:

  rows    every system and signal it reads, with the row check's own readings (each loader's `row_check`: the counts
          per service, day and severity number of the logs and per service, day and status code of the spans, and
          the totals: rows, distinct trace ids, first and last timestamp, access lines, captured routes, durations
          modulo a prime) against the expected values of the tier's dataset (rowcheck.expected, from the dataset's
          Parquet files and manifest), compared by rowcheck.compare;
  schema  every ClickHouse table it reads: SHOW CREATE TABLE of the local table on every node against the statement
          the loader sends now (loaders.ch_insert.local_ddl), compared after the normalization of
          obench.clickstack.ddl (form only: IF NOT EXISTS, codec widths, casts, spaces). The OS-OPT index settings are
          D-249's check (conductor.reuse_problem).

Any difference, a missing table or index, or a reading that fails stops the run before its first unit
(`preflight_failed`, the system, signal and difference in the reason) and is kept in data-check.json. A resumed run
whose load step ran is not checked again here (its load proved the data); D-249 still reads its index settings.
"""
from __future__ import annotations

from . import rowcheck

SIGNALS = ("logs", "spans")
WORKLOAD_SIGNALS = {"w1": SIGNALS, "w2": ("w2",)}      # D-308: a W2 round reads only its one table


def signals_of(env: dict) -> tuple:
    """The signals a round of the env's workload reads (W1 when the env names none)."""
    return WORKLOAD_SIGNALS[env.get("workload") or "w1"]
FILE = "data-check.json"


def _schema_ch(env: dict, system: str, signal: str, loader=None) -> dict:
    """SHOW CREATE TABLE of the signal's local table on every node against the loader's statement now."""
    from .chschema import database_for, table
    from .clickstack import ddl as csddl
    from .env import names
    from .loaders.ch_insert import local_ddl
    db = database_for(names(env), system, signal)
    if loader is not None and hasattr(loader, "show_create"):      # the fake backend
        nodes = loader.show_create(env, signal)
    else:
        from .backends.chhttp import ChHttp
        h = ChHttp(env)
        t = "%s_local" % table(system, signal)
        nodes = {host: h.query("SHOW CREATE TABLE `%s`.`%s`" % (db, t), host=host, timeout_s=120)["rows"][0][0]
                 for host in h.hosts}
    want = local_ddl(db, signal, env, system)
    out = {}
    for host, live in sorted(nodes.items()):
        out[host] = csddl.diff(want, live)
    return {"database": db, "nodes": out, "same": bool(out) and not any(out.values())}


def check(env_of, systems: list, tier_ds: dict, signals=SIGNALS, make_loader=None) -> dict:
    """The data check of one round. env_of(system) -> the system's lane env of the round; tier_ds: the tier's
    dataset (context.dataset). -> {ok, expected_from, checks: [{system, signal, rows: {equal, diff}|error,
    schema: {...}|None}]}."""
    from . import backends
    make_loader = make_loader or backends.make_loader
    exp = rowcheck.expected(tier_ds, tuple(signals))
    checks, ok = [], True
    for s in systems:
        env = env_of(s)
        loader = make_loader(env, s)
        for sig in signals:
            c = {"system": s, "signal": sig}
            try:
                got = loader.row_check(env, sig, exp[sig])
                eq, diff = rowcheck.compare(exp[sig], got)
                c["rows"] = {"equal": eq, "diff": diff, "totals": got.get("totals"),
                             "groups": len(got.get("groups") or {})}
            except Exception as e:  # noqa: BLE001  a reading that fails (a missing table or index) fails the check
                c["rows"] = {"equal": False, "error": "%s: %s" % (type(e).__name__, str(e)[:500])}
            c["schema"] = None
            if s in ("ch", "cs"):
                try:
                    c["schema"] = _schema_ch(env, s, sig, loader)
                except Exception as e:  # noqa: BLE001
                    c["schema"] = {"same": False, "error": "%s: %s" % (type(e).__name__, str(e)[:500])}
            c["ok"] = bool(c["rows"].get("equal")) and (c["schema"] is None or bool(c["schema"].get("same")))
            ok = ok and c["ok"]
            checks.append(c)
    return {"ok": ok and bool(checks), "tier": tier_ds.get("tier"), "manifest": tier_ds.get("manifest_path"),
            "synthetic": any(exp[s].get("synthetic") for s in signals), "checks": checks}


def problem(rec: dict) -> str | None:
    """The one-line reason of a failed check, or None."""
    if rec.get("ok"):
        return None
    parts = []
    for c in rec.get("checks") or []:
        if c.get("ok"):
            continue
        r = c.get("rows") or {}
        what = "%s %s" % (c["system"], c["signal"])
        if r.get("error"):
            parts.append("%s: not readable (%s)" % (what, r["error"][:200]))
        elif not r.get("equal"):
            d = r.get("diff") or {}
            bits = ["%s %s, the dataset %s" % (k[len("totals."):], v.get("got"), v.get("expected"))
                    for k, v in d.items() if k.startswith("totals.")]
            if d.get("groups"):
                g = d["groups"]["first"][0]
                bits.append("%d groups differ (first %s: %s, the dataset %s)" % (
                    d["groups"]["differ"], g["group"], g["got"], g["expected"]))
            parts.append("%s: rows differ: %s" % (what, "; ".join(bits) or "no expected values"))
        sc = c.get("schema")
        if sc is not None and not sc.get("same"):
            if sc.get("error"):
                parts.append("%s: table not readable (%s)" % (what, sc["error"][:200]))
            else:
                for host, d in sorted((sc.get("nodes") or {}).items()):
                    if d:
                        x = d[0]
                        parts.append("%s: the table on %s differs from the current schema file (%s: %s, the file "
                                     "gives %s)" % (what, host, x["kind"], x.get("server"), x.get("source")))
                        break
                if not sc.get("nodes"):
                    parts.append("%s: no ClickHouse node answered" % what)
    if not rec.get("checks"):
        parts.append("nothing was checked")
    return ("the loaded data is not the tier's dataset as the current schema files create it (D-294); load the "
            "tier again: " + "; ".join(parts))[:1500]
