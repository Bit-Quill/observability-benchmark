# SPDX-License-Identifier: Apache-2.0
"""G-17 data invariants I-1..I-6 (docs/data-generation.md section 3.3) on the loaded ClickHouse data, with exact
queries over the generated rows of the round's otel_logs table of the ClickStack schema (D-158): the rows dated before the
dataset end (params.yaml `dataset_end`) plus one day; the ingest streams write the current time (D-143), and the
tables have no row id to tell the rows apart otherwise. Token boundaries follow the OpenSearch standard tokenizer, where `_` joins
words (`log_level` is one token), so `_` counts as a word character. I-6 compares the per-service share of bodies containing `error` (any case)
with the share recorded in the dataset's pools.json (`error_share`)."""
from __future__ import annotations

import json
import os

def _dataset_end() -> str:
    from ..catalog import default
    return str(default().params["dataset_end"]).replace("T", " ").rstrip("Z")


# generated rows only: the streams write the current time, months after the data (D-143). The bound is a day past the
# dataset end because the generated rows run a few seconds past it (tier S: the last log at 00:00:10.795)
GEN = "Timestamp < toDateTime64('%s', 9, 'UTC') + INTERVAL 1 DAY" % _dataset_end()

# (what, violation count expression, filter). The filter must match at least one row: an invariant whose filter
# selects nothing has checked nothing and fails. Access lines are selected by their body prefix `logtype=ws:access`
# (the generator's logtype and http_status are loaded on no system, D-160); the row check (G-03) compares their count
# with the generator's.
CHECKS = {
    "I-1": ("access bodies carry logtype, http_status, uri, user_agent, true_client_ip once and in order",
            "countIf(NOT match(Body, 'logtype=ws:access[^\\\\n]*?http_status=[0-9]+[^\\\\n]*?uri=\"[^\\\\n]*?"
            "user_agent=\"[^\\\\n]*?true_client_ip=')) + countIf(countSubstrings(Body, 'http_status=') != 1)",
            "startsWith(Body, 'logtype=ws:access') AND " + GEN),
    "I-2": ("the tokens logtype and ws:access are adjacent only in the literal logtype=ws:access",
            "countIf(match(lower(Body), '(^|[^a-z0-9_])logtype[^a-z0-9_]+ws[^a-z0-9_]+access([^a-z0-9_]|$)') "
            "AND position(Body, 'logtype=ws:access') = 0)", GEN),
    "I-3": ("the tokens level and error are adjacent only in the literal \"level\":\"ERROR\"",
            "countIf(match(lower(Body), '(^|[^a-z0-9_])level[^a-z0-9_]+error([^a-z0-9_]|$)') "
            "AND position(Body, '\"level\":\"ERROR\"') = 0)", GEN),
    "I-4": ("every body has a word character; JSON bodies never carry an empty LOG_LEVEL",
            "countIf(NOT match(Body, '[A-Za-z0-9_]')) + countIf(isValidJSON(Body) AND JSONHas(Body, 'LOG_LEVEL') "
            "AND JSONExtractString(Body, 'LOG_LEVEL') = '')", GEN),
    "I-5": ("bodies are ASCII", "countIf(match(Body, '[^\\\\x00-\\\\x7F]'))", GEN),
}

# I-7, no capture identity (D-72): the rules of generator/obgen/scrub.py (RE2), on every load. The resource
# attributes are checked per distinct map (they follow the pod), log and span attributes and bodies per row.
SCRUB_ANY = ("(arn:(aws|aws-cn|aws-us-gov):)|(ip-[0-9]{1,3}-[0-9]{1,3}-[0-9]{1,3}-[0-9]{1,3})|"
             "(compute\\.internal|ec2\\.internal)|((^|[^0-9A-Za-z_-])i-[0-9a-f]{8}([0-9a-f]{9})?($|[^0-9A-Za-z_-]))|"
             "((^|[^0-9.])(10\\.[0-9]{1,3}|172\\.(1[6-9]|2[0-9]|3[01])|192\\.168)\\.[0-9]{1,3}\\.[0-9]{1,3}($|[^0-9.]))")
SCRUB_D12 = "(^|[^0-9A-Za-z-])[0-9]{12}($|[^0-9A-Za-z-])"
ACCOUNT_PLACEHOLDER = "000000000000"


def _bad_values(arr: str) -> str:
    return ("arrayExists(v -> match(replaceAll(replaceRegexpAll(v, 'true_client_ip=[^ ]+', ''), 'i-00000000000000000', ''), "
            "'%s'), %s)" % (SCRUB_ANY, arr))


IDENTITY = {
    "logs": ("countIf(%s) + countIf(match(replaceRegexpAll(Body, 'true_client_ip=[^ ]+', ''), '%s'))" % (
        _bad_values("arrayConcat(mapKeys(LogAttributes), mapValues(LogAttributes))"), SCRUB_ANY)),
    "spans": ("countIf(%s) + countIf(match(StatusMessage, '%s'))" % (
        _bad_values("arrayConcat(mapKeys(SpanAttributes), mapValues(SpanAttributes))"), SCRUB_ANY)),
    "resource": ("countIf(ResourceAttributes['cloud.account.id'] NOT IN ('', '%s')) + countIf(%s) + "
                 "countIf(arrayExists(v -> match(replaceAll(v, '%s', ''), '%s'), mapValues(ResourceAttributes)))" % (
                     ACCOUNT_PLACEHOLDER, _bad_values("arrayConcat(mapKeys(ResourceAttributes), "
                                                      "mapValues(ResourceAttributes))"),
                     ACCOUNT_PLACEHOLDER, SCRUB_D12)),
}


def identity_sql(db: str, system: str = "cs") -> list:
    """(name, SQL returning violations, rows checked) for I-7."""
    from ..chschema import table as ch_table
    out = []
    for sig, table in (("logs", ch_table(system, "logs")), ("spans", ch_table(system, "spans"))):
        t = "%s.%s" % (db, table)
        out.append(("%s rows" % sig, "SELECT %s, count() FROM %s WHERE %s" % (IDENTITY[sig], t, GEN)))
        out.append(("%s resources" % sig, "SELECT %s, count() FROM (SELECT mapFromArrays(k, v) AS ResourceAttributes "
                                          "FROM (SELECT DISTINCT mapKeys(ResourceAttributes) AS k, "
                                          "mapValues(ResourceAttributes) AS v FROM %s WHERE %s))" % (
                                              IDENTITY["resource"], t, GEN)))
    return out


def check_sql(table: str, expr: str, where: str) -> str:
    return "SELECT %s, count() FROM %s WHERE %s" % (expr, table, where)


def run(env: dict, out_dir: str, pools_path: str | None = None, system: str = "cs") -> dict:
    """G-17 on one ClickHouse schema's tables: ClickStack (cs) in new runs (D-158); ch, the exporter tables, for a
    run recorded with them."""
    from ..backends.chhttp import ChHttp
    from ..chschema import database
    from ..env import names
    db = database(names(env), system)
    t = f"{db}.otel_logs"
    h = ChHttp(env)
    res, ok = {}, True
    for k, (what, expr, where) in CHECKS.items():
        try:
            n, rows = (int(x) for x in h.query(check_sql(t, expr, where), timeout_s=600)["rows"][0])
            res[k] = {"what": what, "violations": n, "rows_checked": rows, "pass": n == 0 and rows > 0}
            if not rows:
                res[k]["error"] = "the filter (%s) matched 0 rows: nothing was checked" % where
        except Exception as e:  # noqa: BLE001
            res[k] = {"what": what, "error": str(e)[:500], "pass": False}
        ok &= res[k]["pass"]
    i7 = {"what": "no capture identity: account id, instance id, cloud host names, private addresses, 12-digit "
                  "numbers in resource attributes (generator/obgen/scrub.py)", "parts": {}, "pass": True}
    for name, sql in identity_sql(db, system):
        try:
            n, rows = (int(x) for x in h.query(sql, timeout_s=1800)["rows"][0])
            i7["parts"][name] = {"violations": n, "rows_checked": rows}
            if n or not rows:
                i7["pass"] = False
                i7["error"] = "%s: %d violations in %d rows checked" % (name, n, rows)
        except Exception as e:  # noqa: BLE001
            i7["parts"][name] = {"error": str(e)[:500]}
            i7["pass"] = False
            i7["error"] = "%s: %s" % (name, str(e)[:300])
    res["I-7"] = i7
    ok &= i7["pass"]
    want = {}
    if pools_path and os.path.exists(pools_path):
        want = (json.load(open(pools_path)).get("error_share") or {})
    if want:
        rows = h.query(f"SELECT ServiceName, count(), countIf(positionCaseInsensitive(Body, 'error') > 0) FROM {t} "
                       f"WHERE {GEN} GROUP BY ServiceName", timeout_s=600)["rows"]
        got = {s: {"rows": int(n), "error_rows": int(e)} for s, n, e in rows}
        diff = {s: {"pools": w, "loaded": got.get(s)} for s, w in want.items()
                if not got.get(s) or got[s]["rows"] != w["rows"] or got[s]["error_rows"] != w["error_rows"]}
        if not got:
            diff["_"] = "no generated rows in the table: nothing was checked"
        res["I-6"] = {"what": "per-service error share equals pools.json error_share", "pass": not diff,
                      "diff": dict(list(diff.items())[:10]), "services": len(want)}
    else:
        res["I-6"] = {"what": "per-service error share", "pass": False, "error": "pools.json has no error_share"}
    ok &= res["I-6"]["pass"]
    out = {"gate": "G-17", "status": "pass" if ok else "fail", "pass": ok, "table": t, "invariants": res,
           "detail": "; ".join(f"{k}: {v.get('error') or v.get('violations', 'diff')}" for k, v in res.items()
                               if not v["pass"])}
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "g17.json"), "w") as f:
        json.dump(out, f, indent=1)
    return out
