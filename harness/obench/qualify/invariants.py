# SPDX-License-Identifier: Apache-2.0
"""G-17 data invariants I-1..I-6 (docs/data-generation.md section 3.3) on the loaded ClickHouse data, with exact
queries over the generated rows (row ids below the stream base 10^12) of the round's otel_logs table. Token boundaries follow the OpenSearch standard tokenizer, where `_` joins
words (`log_level` is one token), so `_` counts as a word character. I-6 compares the per-service share of bodies containing `error` (any case)
with the share recorded in the dataset's pools.json (`error_share`)."""
from __future__ import annotations

import json
import os

CHECKS = {
    "I-1": ("access bodies carry logtype, http_status, uri, user_agent, true_client_ip once and in order, and the "
            "status equals the http_status attribute",
            "SELECT countIf(NOT match(Body, 'logtype=ws:access[^\\\\n]*?http_status=[0-9]+[^\\\\n]*?uri=\"[^\\\\n]*?"
            "user_agent=\"[^\\\\n]*?true_client_ip=')) + countIf(countSubstrings(Body, 'http_status=') != 1) "
            "+ countIf(extract(Body, 'http_status=([0-9]+)') != HttpStatus) FROM {t} WHERE LogType = 'ws:access' AND RowId < 1000000000000"),
    "I-2": ("the tokens logtype and ws:access are adjacent only in the literal logtype=ws:access",
            "SELECT countIf(match(lower(Body), '(^|[^a-z0-9_])logtype[^a-z0-9_]+ws[^a-z0-9_]+access([^a-z0-9_]|$)') "
            "AND position(Body, 'logtype=ws:access') = 0) FROM {t} WHERE RowId < 1000000000000"),
    "I-3": ("the tokens level and error are adjacent only in the literal \"level\":\"ERROR\"",
            "SELECT countIf(match(lower(Body), '(^|[^a-z0-9_])level[^a-z0-9_]+error([^a-z0-9_]|$)') "
            "AND position(Body, '\"level\":\"ERROR\"') = 0) FROM {t} WHERE RowId < 1000000000000"),
    "I-4": ("every body has a word character; JSON bodies never carry an empty LOG_LEVEL",
            "SELECT countIf(NOT match(Body, '[A-Za-z0-9_]')) + countIf(isValidJSON(Body) AND JSONHas(Body, 'LOG_LEVEL') "
            "AND JSONExtractString(Body, 'LOG_LEVEL') = '') FROM {t} WHERE RowId < 1000000000000"),
    "I-5": ("bodies are ASCII", "SELECT countIf(match(Body, '[^\\\\x00-\\\\x7F]')) FROM {t} WHERE RowId < 1000000000000"),
}


def run(env: dict, out_dir: str, pools_path: str | None = None) -> dict:
    from ..backends.chhttp import ChHttp
    from ..env import names
    db = names(env)["ch_database"]
    t = f"{db}.otel_logs"
    h = ChHttp(env)
    res, ok = {}, True
    for k, (what, sql) in CHECKS.items():
        try:
            n = int(h.query(sql.format(t=t), timeout_s=600)["rows"][0][0])
            res[k] = {"what": what, "violations": n, "pass": n == 0}
        except Exception as e:  # noqa: BLE001
            res[k] = {"what": what, "error": str(e)[:500], "pass": False}
        ok &= res[k]["pass"]
    want = {}
    if pools_path and os.path.exists(pools_path):
        want = (json.load(open(pools_path)).get("error_share") or {})
    if want:
        rows = h.query(f"SELECT ServiceName, count(), countIf(positionCaseInsensitive(Body, 'error') > 0) FROM {t} "
                       f"WHERE RowId < 1000000000000 GROUP BY ServiceName", timeout_s=600)["rows"]
        got = {s: {"rows": int(n), "error_rows": int(e)} for s, n, e in rows}
        diff = {s: {"pools": w, "loaded": got.get(s)} for s, w in want.items()
                if not got.get(s) or got[s]["rows"] != w["rows"] or got[s]["error_rows"] != w["error_rows"]}
        res["I-6"] = {"what": "per-service error share equals pools.json error_share", "pass": not diff,
                      "diff": dict(list(diff.items())[:10]), "services": len(want)}
    else:
        res["I-6"] = {"what": "per-service error share", "pass": False, "error": "pools.json has no error_share"}
    ok &= res["I-6"]["pass"]
    out = {"gate": "G-17", "status": "pass" if ok else "fail", "pass": ok, "table": t, "invariants": res,
           "detail": "; ".join(f"{k}: {v.get('violations', v.get('error', 'diff'))}" for k, v in res.items()
                               if not v["pass"])}
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "g17.json"), "w") as f:
        json.dump(out, f, indent=1)
    return out
