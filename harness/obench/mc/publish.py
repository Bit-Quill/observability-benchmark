# SPDX-License-Identifier: Apache-2.0
"""Mission Control publisher: precomputed dashboard JSON from the campaign engine's files and the S3 archives.

    python -m obench.mc.publish --bindings B.yaml --bucket MC_BUCKET [--interval 60] [--once] [--out DIR]

Inputs, all read-only:
- the engine's state and status files under the campaign home (state/campaign-state.json, www/campaign-status.json,
  stacks/<run>/env.json, stacks/<run>/record-<job>.json, stacks/<run>/sweep/*.json, state/frozen-*.json and any
  tuning selection records state/{tune,selection}*.json);
- S3: each stack's host sampler chunks (runs/<run>/hostmon/<host>/), its archived conductor folder
  (runs/<run>/conductor/<conductor run>/: state.json and per-unit result.json);
- CloudWatch: the OpenSearch domain's own service metrics (AWS/ES).
It never opens a connection to the engine process, a system under test, a load client or an engine endpoint, so it
cannot change what a run measures. The engine does not know it exists; stopping it changes nothing.

Outputs (s3://MC_BUCKET/data/<name>.json, Cache-Control no-store, written only when the content changed):
campaign, events, loading, resources, results, repro, failures.

failures.json (schema obench-mc-failures/1): `records`, one per unit attempt that did not end `done` (failed,
invalid, error, stopped, unknown), in the job's current conductor runs and in the runs they superseded (aborted
attempts, superseded post-plans, the main plan's units a post-plan reruns); current records first, then superseded,
each newest first. A record: job, stack, stack_run, conductor_run, run_label, run_kind (current, main,
post_superseded, aborted), unit, round, test, side, attempt, status, started, ended, step; counts (true when no later
run replaced it) and superseded_by {conductor_run, decision, label}; error (redacted, at most 4 KB) and error_class;
gates_failed [{id, name, status, measured, limit, unit, message}] from gates.json; for sweeps, hold and peak `sweep`
{last_step {label, offered_rps, achieved_rps, p99_ms, error_rate, inflight_cap_full}, running_step, saturation,
reading, verdict}; log_tail (at most 40 lines at WARNING/ERROR or of a traceback); evidence (the attempt folder in
the stack's data bucket); cause (one line for the matrix tooltip). `runs`: per run its kind, superseded_by and, for
runs that are not current, every unit's status. Every text passes redact_text and the document the DENY check; the
document is capped at 1.5 MB (log tails dropped first).
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import hashlib
import html
import json
import os
import re
import sys
import time
from pathlib import Path

import yaml

# Installed as files next to each other on the controller (publisher-install.sh): those copies are used, never an
# `obench` package the Python environment happens to resolve (the controller venv's editable install points at the
# engine's code tree, which can be older than the deployed publisher). In the repo and the tests: the package.
_HERE = Path(__file__).resolve().parent
# The obench modules publish.py itself imports (report.floor, mergefail and what they import) are installed beside it
# as the package obench_mc_lib (tools/mc_publisher_lib.py, D-192): a relative import has no parent package in a
# script, and the engine's `obench` can be older than the publisher.
if (_HERE / "campaign_status.py").exists():  # pragma: no cover
    sys.path.insert(0, str(_HERE))
    import explain as explain_mod  # type: ignore
    import campaign_status as cstatus  # type: ignore
    from obench_mc_lib import mergefail  # type: ignore
    from obench_mc_lib.report import floor  # type: ignore
else:
    from obench.mc import explain as explain_mod
    from obench.campaign import status as cstatus
    from obench import mergefail
    from obench.report import floor

KEEP_S = 6 * 3600            # series window kept per host and metric
RESULTS_EVERY_S = 300        # archived result folders change once per unit at most
HOSTS_EVERY_S = 600          # host list per stack
NEW_RUN_GRACE_S = 2 * RESULTS_EVERY_S   # a round's first archived units reach S3 within two results polls
HISTORY_PHASES = ("halted", "rejected", "failed_deploy")
CONCISE_FILE = "concise.html"   # obench.report.concise.FILE: the concise view beside a merged report (D-122)
SENSITIVE = re.compile(r"(^|_)(ip|ips|public_ip|private_ip|private_dns|host|hosts|ssh|key|intra_key|secret|"
                       r"secret_arn|password|endpoint|ca_file|ca_s3|instance_id)$", re.I)


# Values that must never leave the controller in a dashboard document: capture-host names and addresses, instance
# and container ids. A matching string value is replaced before writing; a document that still matches after that is
# refused (not written at all). D-191: account ids and ARNs are not on the list (an account id is an identifier, not a
# credential); credentials and secrets are removed by redact_text (SECRETS, SECRET_KV) and by key name (SENSITIVE).
DENY = [re.compile(x) for x in (r"ip-\d{1,3}-\d{1,3}-\d{1,3}-\d{1,3}(?!\d)", r"compute\.internal",
                                 r"\bi-[0-9a-f]{8,17}\b", r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")]
CONTAINER_ID = re.compile(r"\b[0-9a-f]{64}\b")
HASH_KEY = re.compile(r"(hash|sha256|sha|digest)$", re.I)   # 64-hex values under these keys are content hashes
# D-204: a 64-hex value is a content hash when any key on its path names a hash (a DDL hash: the table name under
# `ddl_sha256`) or it is under `schema_files` (a schema file's hash under its file name; D-286: also the merged
# report's `run_schema_files` and `build_tree_schema_files`); container ids are not
HASH_PATH_KEY = re.compile(r"(hash|sha256|sha|digest)(_|$)", re.I)
HASH_TREES = ("schema_files", "run_schema_files", "build_tree_schema_files")


def hash_path(path) -> bool:
    """D-204: a 64-hex value at this key path is a content hash."""
    return any(isinstance(k, str) and (HASH_PATH_KEY.search(k) or k in HASH_TREES) for k in path)


def json_hashes(txt: str) -> set:
    """D-204: the 64-hex values of a JSON text that sit at a hash path (hash_path); empty when it is not JSON."""
    try:
        doc = json.loads(txt)
    except (ValueError, TypeError):
        return set()
    out = set()

    def walk(x, path):
        if isinstance(x, dict):
            for k, v in x.items():
                walk(v, path + (str(k),))
        elif isinstance(x, list):
            for v in x:
                walk(v, path)
        elif isinstance(x, str) and hash_path(path):
            out.update(CONTAINER_ID.findall(x))
    walk(doc, ())
    return out
REDACTED = "[redacted]"
IPV4 = DENY[-1]
# A ClickHouse build number (26.10.5.57) has the shape of an IPv4 address. It is a version, not an address, where the
# same text marks it as one: its release tag (v26.10.5.57-stable) appears there, or it is the value of a key whose
# name contains "version". Those values are kept; every other dotted quad is still an address and is replaced.
VERSION_TAG = re.compile(r"\bv((?:\d{1,3}\.){3}\d{1,3})-(?:stable|lts|prestable|testing)\b")
VERSION_KV = re.compile(r'"[\w.-]*version[\w.-]*"\s*:\s*(\[[^\]]*\]|"[^"]*")', re.I)
VERSION_KEY = re.compile(r"version", re.I)


# D-188: also a version where a version word, `v` or `tag` stands right before it in the text as a reader sees it
# (tags and quotes between them skipped): "ClickHouse 26.10.5.57", "SQL plugin at tag 3.7.0.0". An address in an
# error text ("ipv4:192.0.2.17:3550", "connect to 10.0.1.5") has none of these and is still replaced.
VERSION_BEFORE = re.compile(r"(?:\b(?:clickhouse|opensearch|version|versions|ver|tag|release|build|plugin)\b"
                            r"[\s:=\"'(]{0,3}|(?<![\w.])v)$", re.I)
_MARKUP = re.compile(r"<[^>]{0,200}>|&(?:quot|#x27|#39|nbsp);")


def versions_in(txt: str) -> set:
    """The dotted-quad values the text marks as versions (VERSION_TAG, VERSION_KV, VERSION_BEFORE)."""
    keep = set(VERSION_TAG.findall(txt))
    for v in VERSION_KV.findall(txt):
        keep.update(m.group(0) for m in IPV4.finditer(v.replace('"', " ")))
    for m in IPV4.finditer(txt):
        if m.group(0) not in keep and VERSION_BEFORE.search(_MARKUP.sub(" ", txt[max(0, m.start() - 240):m.start()])[-24:]):
            keep.add(m.group(0))
    return keep


def _kept(d, txt: str, m, keep: set) -> bool:
    return d is IPV4 and m.group(0) in keep


def _deny_hit(d, txt: str, keep: set) -> bool:
    return any(not _kept(d, txt, m, keep) for m in d.finditer(txt))


def deny_sub(txt: str) -> str:
    """Every denylisted value in the text replaced in place; versions shaped like addresses (versions_in) are
    kept."""
    keep = versions_in(txt)
    for d in DENY:
        txt = d.sub(lambda m, d=d, t=txt: m.group(0) if _kept(d, t, m, keep) else REDACTED, txt)
    return txt


def deny_scrub(x, key="", path=()):
    if isinstance(x, dict):
        return {k: deny_scrub(v, str(k), path + (str(k),)) for k, v in x.items()
                if not any(d.search(str(k)) for d in DENY)}
    if isinstance(x, list):
        return [deny_scrub(v, key, path) for v in x]
    if isinstance(x, str):
        keep = versions_in(x) | ({x.strip()} if VERSION_KEY.search(key) else set())
        if any(_deny_hit(d, x, keep) for d in DENY) or (CONTAINER_ID.search(x) and not (HASH_KEY.search(key)
                                                                                     or hash_path(path))):
            return REDACTED
        return x
    if isinstance(x, float):   # 4 decimals are enough for the dashboard
        return round(x, 4)
    return x


def denied(body: str, ec2: bool = False) -> list:
    """Denylist matches left in a serialized document (content hashes under hash keys, and in a JSON document at a
    hash path (D-204), excepted). ec2: a full merged report, whose EC2 host table keeps its instance ids
    (ec2_mask)."""
    if ec2:
        body = ec2_mask(body)[0]
    keep = versions_in(body)
    hits = [d.pattern for d in DENY if _deny_hit(d, body, keep)]
    hashes = json_hashes(body) if CONTAINER_ID.search(body) else set()
    for m in CONTAINER_ID.finditer(body):
        pre = body[max(0, m.start() - 40):m.start()]
        if m.group(0) not in hashes and not re.search(r'(hash|sha256|sha|digest)":"?$', pre, re.I):
            hits.append("64-hex id")
            break
    return hits


# The full merged report's per-host table of the self-managed EC2 hosts sits between these markers
# (obench.report.envinfo.EC2_OPEN, EC2_CLOSE). Only there, and only in a merged report's index.html (redact_report and
# denied with ec2=True), an instance id cell and an instance ARN cell (its account as recorded, D-191) are kept. A
# page with no block, or more than one, gets no exception; a block holding anything else the denylist matches (an
# address, a host name) gets none either, so every value in it is redacted.
EC2_OPEN, EC2_CLOSE = "<!--obench:ec2-hosts-->", "<!--/obench:ec2-hosts-->"
EC2_CELL = re.compile(r"<td><code>(?:i-[0-9a-f]{8,17}|arn:aws(?:-[a-z]+)*:ec2:[a-z]{2}(?:-[a-z]+)+-\d:"
                      r"(?:\d{12}|&lt;account&gt;):instance/i-[0-9a-f]{8,17})</code></td>")
_EC2_SLOT = re.compile("\x00ec2:(\\d+)\x00")


def ec2_mask(txt: str):
    """(text, cells): the EC2 host table's id and ARN cells replaced by slots, when the text has exactly one marked
    block and nothing else in it is denied; else (txt, [])."""
    if "\x00ec2:" in txt or txt.count(EC2_OPEN) != 1 or txt.count(EC2_CLOSE) != 1:
        return txt, []
    i, j = txt.index(EC2_OPEN), txt.index(EC2_CLOSE) + len(EC2_CLOSE)
    if j < i:
        return txt, []
    cells = []

    def slot(m):
        cells.append(m.group(0))
        return "\x00ec2:%d\x00" % (len(cells) - 1)
    blk = EC2_CELL.sub(slot, txt[i:j])
    if not cells or denied(blk):
        return txt, []
    return txt[:i] + blk + txt[j:], cells


def ec2_unmask(txt: str, cells) -> str:
    return _EC2_SLOT.sub(lambda m: cells[int(m.group(1))], txt) if cells else txt


def json_kept(src: str, out: str) -> bool:
    """D-191: a JSON report stays JSON. False when `src` parses as JSON and its redacted `out` does not (the
    publisher then refuses the file); True otherwise. The remaining rules replace text inside strings only (an
    address, a host name, an instance or container id has no quote or number-only shape), so this does not happen;
    the check makes sure that a JSON file is never published as something else."""
    if not src.lstrip().startswith(("{", "[")):
        return True
    try:
        json.loads(src)
    except ValueError:
        return True
    try:
        json.loads(out)
        return True
    except ValueError:
        return False


def failure_text(x):
    """A reason as text, or None for an empty value (None, "", "None")."""
    return None if x in (None, "", "None", "null") else str(x)


def iso(t=None):
    return dt.datetime.fromtimestamp(time.time() if t is None else t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


NEW_GROUP_GRACE_S = 180    # a group's first unit reaches the dashboard within one engine poll plus one publish


def _age_s(ts):
    """Seconds since an ISO UTC time, or None when it is not one."""
    try:
        return time.time() - dt.datetime.strptime(str(ts)[:19], "%Y-%m-%dT%H:%M:%S").replace(
            tzinfo=dt.timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def scrub(x):
    """Drop addresses, host names, keys and credential references from anything shown on the dashboard."""
    if isinstance(x, dict):
        return {k: scrub(v) for k, v in x.items() if not SENSITIVE.search(str(k))}
    if isinstance(x, list):
        return [scrub(v) for v in x]
    return x


def run_number(v):
    """The engine names runs 7 or "run-7"."""
    if isinstance(v, int):
        return v
    m = re.match(r"^(?:run-)?(\d+)$", str(v or ""))
    return int(m.group(1)) if m else None


def read_json(p):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return None


UNIT_RE = r"(r\d+)-([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*)-(%s)" % cstatus.UNIT_SYSTEMS   # round, test, system of a unit id


def unit_key_parts(key):
    """'.../r1-TC-SER-01-cs/a1/result.json' -> ('r1', 'TC-SER-01', 'cs', 'a1'): the unit's own system suffix."""
    m = re.search(r"/%s/(a\d+)/result\.json$" % UNIT_RE, key)
    return m.groups() if m else None


def unit_parts(key):
    """'.../r1-TC-SER-01-os/a1/result.json' -> ('r1', 'TC-SER-01', 'os', 'a1'); test ids with a letter suffix
    (TC-CON-03S) and without a number (SAT-PROBE, COMPAT) too. The third part is the Mission Control side: a
    ClickStack unit (-cs) is on the ClickHouse side ('ch')."""
    p = unit_key_parts(key)
    return (p[0], p[1], cstatus.system_side(p[2]), p[3]) if p else None


def unit_id_parts(unit):
    """'r1-TC-SER-01-cs' -> ('r1', 'TC-SER-01', 'cs'), else None."""
    m = re.match(r"^%s$" % UNIT_RE, unit or "")
    return m.groups() if m else None


def _f(v, d=1):
    return ("%%.%df" % d) % v if isinstance(v, (int, float)) and v == v else "n/a"


def unit_headline(test, res) -> str | None:
    """One line of a done unit's result for the test panel: the knee of a sweep, the held rate, the peak."""
    if not isinstance(res, dict):
        return None
    if isinstance(res.get("holds"), dict):
        return "; ".join("%s: %s" % (k, v.get("label") or "sustained %s req/s" % _f(v.get("sustained_rps")))
                         for k, v in res["holds"].items() if isinstance(v, dict)) or None
    if isinstance(res.get("peaks"), dict):
        out = []
        for k, v in res["peaks"].items():
            pk = (v or {}).get("peak") or {}
            out.append("%s: peak %s req/s OK at step %s, p99 %s ms, errors %s%%; stop: %s" % (
                k, _f(pk.get("achieved_rps")), pk.get("step"), _f(pk.get("p99_ms"), 0),
                _f(100 * (pk.get("error_rate") or 0), 2), v.get("stop_reason") or v.get("stop") or "-"))
        return "; ".join(out) or None
    if test == "TC-CAL-02" and isinstance(res.get("kinds"), dict):     # D-181: the query-path floor, unscored
        return floor.line(res)
    rd = res.get("reading") if isinstance(res.get("reading"), dict) else None
    if rd and "max_rate_at_slo" in rd:
        sat = res.get("saturation") if isinstance(res.get("saturation"), dict) else {}
        return "knee %s req/s at p99 <= %s ms (step %s)%s" % (
            _f(rd.get("max_rate_at_slo")), _f(res.get("slo_p99_ms"), 0), (rd.get("best") or {}).get("step"),
            "; %s" % sat["label"] if sat.get("label") else "")
    return None


def ingest_merges(u: dict, res: dict) -> dict:
    """D-179: a TC-ING-01 unit's failed OS-OPT segment merges (result.json `merge_failures`) on its Mission Control
    record: the per-index counts and, appended to its one line, "[merges failed (G-21, reported): ...]"."""
    mf = res.get("merge_failures") if isinstance(res, dict) and isinstance(res.get("merge_failures"), dict) else {}
    if mf:
        u.setdefault("ingest", {})["merge_failures"] = mf
        u["headline"] = ((u.get("headline") or "") + " [%s]" % redact_text(mergefail.mc_line(mf))).strip()[:600]
    return u


def serial_summary(res: dict) -> dict:
    """Per-query p50/p95/p99 (ms) from a serial-test result.json, when present."""
    out = {}
    qs = res.get("queries") if isinstance(res, dict) else None
    for q, v in (qs.items() if isinstance(qs, dict) else []):
        if not isinstance(v, dict):
            continue
        s = v.get("summary") or {}
        if "p50" in s or "median" in s:
            # only the percentiles the result has (a serial result has p50/p90/p99, no p95); n = measured samples
            r = {"p50": s.get("p50", s.get("median")), "n": s.get("n"), "errors": v.get("errors", 0)}
            for k in ("p90", "p95", "p99", "max"):
                if s.get(k) is not None:
                    r[k] = s[k]
            out[q] = r
    return out


def sweep_detail(pg) -> str | None:
    """D-79: the running open-loop step of a round from its conductor's progress.json, for the running line:
    `<unit>: step <label> at <rate> req/s offered, <ok> OK, <errors> errors, p99 <ms> ms (interim, last 60 s)`,
    then the step that ended last. None without a step."""
    if not isinstance(pg, dict):
        return None
    c = pg.get("counters") or {}
    ls = c.get("last_step") or {}
    parts = []
    if c.get("step"):
        p99 = c.get("p99_ms_60s")
        tgt = (" (knee target p99 %.0f ms)" % c["target_p99_ms"]) if c.get("target_p99_ms") else ""
        parts.append("step %s at %.1f req/s offered%s, %s OK, %s errors, %s" % (
            c["step"], float(c.get("offered_rps") or 0), tgt, c.get("step_ok", 0), c.get("step_errors", 0),
            "p99 %.0f ms (interim, last 60 s)" % p99 if p99 is not None else "no answer in the last 60 s yet"))
    if ls.get("step"):
        parts.append("last step %s: %.1f of %.1f req/s OK, p99 %s, errors %.1f%%" % (
            ls["step"], float(ls.get("achieved_rps") or 0), float(ls.get("offered_rps") or 0),
            "%.0f ms" % ls["p99_ms"] if isinstance(ls.get("p99_ms"), (int, float)) and ls["p99_ms"] == ls["p99_ms"]
            else "n/a", 100.0 * float(ls.get("error_rate") or 0)))
    if not parts:
        return None
    return "%s: %s" % (pg.get("unit") or pg.get("step") or "-", "; ".join(parts))


def decision_of(plan) -> str | None:
    """The decision a plan file's name carries: plans/<name>-d80.yaml -> 'D-80'."""
    m = re.search(r"[-_]d(\d{2,3})(?=$|[-_.])", os.path.basename(str(plan or "")), re.I)
    return "D-%s" % m.group(1) if m else None


# ---------------------------------------------------------------- failure records (failures.json)
# One record per unit attempt that did not end `done`, in the current conductor runs and in the runs they superseded
# (the main plan's units a post-plan reruns, superseded post-plans, aborted attempts): what failed, how (error, gates,
# the sweep step reached and its verdict), where (job, stack, conductor run, attempt), when, and whether it counts.
FAIL_STATUSES = ("failed", "invalid", "error", "stopped", "unknown")
ERROR_CAP = 4096             # bytes of error text per record
LOG_LINES = 40               # filtered log lines per record
FAILURES_CAP = 1_500_000     # bytes per campaign document; log tails are dropped first, then the oldest records
SUPERSEDED_EVERY_S = 1800    # a superseded or aborted run's archive no longer changes
SWEEP_TYPES = ("sweep", "hold", "peak")
# Values never published beyond the DENY list: access keys, secrets after a keyword, private keys, AWS host names.
SECRETS = [re.compile(x, re.I) for x in (
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)",
    r"\bA(?:KIA|SIA)[0-9A-Z]{16}\b",
    r"\b[\w.-]+\.(?:compute\.amazonaws\.com|es\.amazonaws\.com|aoss\.amazonaws\.com|compute\.internal|ec2\.internal)\b",
)]
SECRET_KV = re.compile(r"((?:aws_secret_access_key|aws_session_token|secret_access_key|session_token|x-amz-security-token|"
                       r"password|passwd|secret|token|api[_-]?key|authorization)[\"']?\s*[:=]\s*[\"']?)"
                       r"(?:(?:Basic|Bearer|AWS4-HMAC-SHA256)\s+)?[^\s\"',}]+", re.I)
LOG_KEEP = re.compile(r"WARNING|ERROR|CRITICAL|FATAL|Traceback|Exception|\w+Error\b|^\s+File \"|timed out")
GATE_BAD = ("fail", "failed", "warn", "invalid", "error")


def redact_text(s) -> str:
    """Error and log text with every denylisted or secret value replaced in place (the rest of the text stays)."""
    s = str(s)
    for r in SECRETS:
        s = r.sub(REDACTED, s)
    s = SECRET_KV.sub(lambda m: m.group(1) + REDACTED, s)
    return CONTAINER_ID.sub(REDACTED, deny_sub(s))


def redact_event_text(s) -> str:
    """An event line with each denylisted or secret value replaced in place (redact_text); its words, account ids and
    ARNs are kept (D-191)."""
    return redact_text(str(s))


def error_class(err) -> str | None:
    """'TimeoutExpired: ...' -> 'TimeoutExpired'; 'D-77 not saturated: ...' -> 'D-77'."""
    if not failure_text(err):
        return None
    m = re.match(r"^\s*(D-\d+)\b", str(err)) or re.match(r"^\s*([A-Za-z_][\w.]*(?:Error|Exception|Expired|Timeout|Exit))\b",
                                                        str(err))
    return m.group(1) if m else "error"


def log_tail(text, limit=LOG_LINES) -> list:
    """The last `limit` lines of a log that are at WARNING/ERROR or part of a traceback."""
    out = [ln.rstrip()[:400] for ln in str(text or "").splitlines() if LOG_KEEP.search(ln)]
    return [redact_text(x) for x in out[-limit:]]


def bad_gates(gates, manifest=None, result=None) -> list:
    """Every gate of a unit's gates.json that did not pass: id, name, status, measured value, limit, unit, message."""
    out = []
    params = (manifest or {}).get("params") or {}
    res = result if isinstance(result, dict) else {}
    for g in gates if isinstance(gates, list) else []:
        if not isinstance(g, dict) or str(g.get("status") or "").lower() not in GATE_BAD:
            continue
        vals = g.get("values") if isinstance(g.get("values"), dict) else {}
        rec = {"id": g.get("gate") or g.get("id"), "name": g.get("title") or g.get("name"), "status": g.get("status"),
               "message": redact_text(g.get("detail") or g.get("message") or "")[:600],
               "measured": g.get("measured", g.get("value")), "limit": g.get("limit", g.get("threshold")),
               "unit": g.get("unit"), "blocking": g.get("blocking")}
        if rec["id"] == "G-06" and isinstance(vals.get("lag_p99_ms"), dict) and vals["lag_p99_ms"]:
            lag = {k: v for k, v in vals["lag_p99_ms"].items() if isinstance(v, (int, float))}
            if lag:
                worst = max(lag, key=lag.get)
                rec.update(measured=round(lag[worst], 1), unit="ms", measured_at=worst,
                           limit=rec["limit"] if rec["limit"] is not None else
                           res.get("lateness_limit_ms", params.get("lateness_ms")),
                           per_step={k: round(v, 1) for k, v in lag.items()})
        elif rec["id"] == "G-07" and rec["limit"] is None:
            rec.update(measured=vals.get("rejected", vals.get("error_rate")),
                       limit=res.get("max_error_rate", params.get("max_error_rate")))
        if rec["id"] == "G-07" and isinstance(vals.get("failed"), list) and vals["failed"]:
            # D-173: what the client recorded for each failed execution (its requests.parquet), first ones only
            rec["failed_total"] = vals.get("failed_total") or len(vals["failed"])
            rec["failed_executions"] = json.loads(redact_text(json.dumps(vals["failed"][:5], default=str)))
        if rec["id"] == "G-07" and isinstance(vals.get("by_query"), dict) and vals["by_query"]:
            # D-184: the queries left out of scoring for engine-side failures: failed/total, kinds, HTTP, reason
            rec["excluded_queries"] = json.loads(redact_text(json.dumps([
                {"query": q, "failed": e.get("failed"), "total": e.get("total"), "kinds": e.get("kinds"),
                 "http": e.get("http"), "reason": (e.get("reasons") or [None])[0]}
                for q, e in sorted(vals["by_query"].items())][:10], default=str)))
        if rec["measured"] is None and vals:
            rec["values"] = json.loads(json.dumps(vals, default=str)[:1000]) if len(json.dumps(vals, default=str)) <= 1000 \
                else {"truncated": True}
        out.append({k: v for k, v in rec.items() if v not in (None, "", {})})
    return out


def sweep_view(result, gates=None, manifest=None, unit_error=None) -> dict | None:
    """For a sweep, hold or peak unit: the last step reached (label, offered and achieved req/s, p99, error rate,
    in-flight cap full) and the saturation verdict with its reason; with no step in the result (the unit errored),
    the last step that completed per gate G-06 and the step that was running then."""
    res = result if isinstance(result, dict) else {}
    out = {}
    steps = [s for s in res.get("steps") or [] if isinstance(s, dict)]
    if steps:
        s = steps[-1]
        out["last_step"] = {"label": s.get("step"), "offered_rps": s.get("offered_rps"),
                            "achieved_rps": s.get("achieved_rps"), "p99_ms": s.get("p99_ms"),
                            "error_rate": s.get("error_rate"), "inflight_cap_full": s.get("inflight_cap_full"),
                            "search": s.get("search"), "repeat": s.get("repeat"), "rerun_of": s.get("rerun_of"),
                            "driver_stall": bool(s.get("driver_stall"))}
        out["steps_run"] = len(steps)
        # D-108: the steps run again (attempt 1 replaced by attempt 2) and the steps not measured (a driver stall)
        rr = [{"step": x.get("rerun_of"), "rerun_step": x.get("step"), "reason": redact_text(str(
            x.get("rerun_reason") or ""))[:300]} for x in steps if x.get("rerun_of") and not x.get("repeat")]
        if rr:
            out["reruns"] = rr
        ns = [{"step": x.get("step"), "stall": redact_text(", ".join(str(p) for p in (x.get("driver_stall") or {}).get(
            "processes") or []))[:200]} for x in steps if x.get("driver_stall")]
        if ns:
            out["not_measured"] = ns
    else:
        g6 = next((g for g in gates or [] if isinstance(g, dict) and g.get("gate") == "G-06"), None)
        lag = ((g6 or {}).get("values") or {}).get("lag_p99_ms")
        planned = ["%s%%" % ("%g" % p) for p in ((manifest or {}).get("params") or {}).get("steps_pct") or []]
        if isinstance(lag, dict) and lag:
            done = list(lag)
            out["last_step"] = {"label": done[-1], "basis": "last step with a G-06 reading (the result has no steps)"}
            out["steps_run"] = len(done)
            if planned and done[-1] in planned and planned.index(done[-1]) + 1 < len(planned):
                out["running_step"] = planned[planned.index(done[-1]) + 1]
    sat = res.get("saturation") if isinstance(res.get("saturation"), dict) else {}
    if sat:
        out["saturation"] = {"label": sat.get("label"), "saturated": sat.get("saturated"),
                             "reason": sat.get("stop_reason") or res.get("stop_reason"),
                             "step_above": sat.get("step_above"), "reading_step": sat.get("reading_step")}
    rd = res.get("reading") if isinstance(res.get("reading"), dict) else {}
    if rd:
        out["reading"] = {"max_rate_at_slo": rd.get("max_rate_at_slo"), "best_step": (rd.get("best") or {}).get("step"),
                          "saturating_step": rd.get("saturating_step"), "scored": rd.get("scored")}
    srch = res.get("search") if isinstance(res.get("search"), dict) else {}
    if srch.get("fail"):
        out["search_fail"] = srch.get("fail")
    v = None
    if failure_text(unit_error) and re.match(r"^\s*D-\d+", str(unit_error)):
        v = str(unit_error)
    elif srch.get("fail"):
        v = "D-79 FAIL: %s" % srch["fail"]
    elif sat.get("label"):
        v = sat["label"]
    if v:
        out["verdict"] = redact_text(v)[:600]
    if res.get("slo_p99_ms") is not None:
        out["slo_p99_ms"] = res.get("slo_p99_ms")
    return out or None


def short_cause(status, error, gates, sweep, d77=None) -> str:
    """One line for the matrix tooltip: 'error: driver worker timed out after 844 s at step 85%'. A D-77 failure is
    caused by its d77 reason (the system was not shown saturated), never by a gate that only warned (H-30); a gate
    that warned is named as a warning."""
    err = failure_text(error)
    if err and not str(err).startswith("D-77 not saturated"):
        m = re.search(r"TimeoutExpired: Command .*?obench\.drivers\.(\w+)', '(\w+)'.*?timed out after ([\d.]+) seconds", err)
        if m:
            at = (sweep or {}).get("running_step")
            sp = re.search(r"spec-(\d+)-\d+\.json", err)
            where = " at step %s" % at if at else (" at worker spec %s" % sp.group(1) if sp else "")
            return "%s: driver %s timed out after %.0f s%s" % (status, m.group(2), float(m.group(3)), where)
        first = err.strip().splitlines()[0] if err.strip() else err
        return "%s: %s" % (status, first[:160])
    if d77:
        return "%s: D-77 not saturated: %s" % (status, "; ".join(str(x) for x in d77)[:200])
    if err:
        return "%s: %s" % (status, err.strip().splitlines()[0][:160])
    gates = sorted(gates or [], key=lambda g: str(g.get("status")).lower() == "warn")   # failed gates first
    if gates and str(gates[0].get("status")).lower() != "warn":
        g = gates[0]
        val = (" (%s%s against %s)" % (g.get("measured"), " " + g["unit"] if g.get("unit") else "", g.get("limit"))
               if g.get("measured") is not None and g.get("limit") is not None else "")
        fx = g.get("failed_executions") or []
        if fx and isinstance(fx[0], dict) and fx[0].get("line"):    # D-173: the failure the client saw, one line
            n = int(g.get("failed_total") or len(fx))
            return "%s: gate %s %s %s: %d failed execution%s, first: %s" % (
                status, g.get("id"), g.get("name") or "", g.get("status"), n, "" if n == 1 else "s",
                str(fx[0]["line"])[:300])
        return "%s: gate %s %s %s%s" % (status, g.get("id"), g.get("name") or "", g.get("status"), val)
    if (sweep or {}).get("verdict"):
        return "%s: %s" % (status, sweep["verdict"][:160])
    if gates:
        g = gates[0]
        xq = next((x.get("excluded_queries") for x in gates if x.get("excluded_queries")), None)
        if xq:          # D-184: a serial latency unit whose engine-side failures are a result
            return "%s: %d quer%s left out of scoring for failed executions (D-184): %s" % (
                status, len(xq), "y" if len(xq) == 1 else "ies", "; ".join(
                    "%s %s/%s %s, %s, %s" % (x.get("query"), x.get("failed"), x.get("total"), ",".join(
                        "%s %s" % (k, n) for k, n in sorted((x.get("kinds") or {}).items())),
                        ("HTTP " + ",".join(str(h) for h in x["http"])) if x.get("http") else "no HTTP status",
                        str(x.get("reason") or "")[:120]) for x in xq))[:600]
        return "%s: no failed gate (warning only: gate %s %s)" % (status, g.get("id"), g.get("name") or "")
    return "%s: the conductor recorded no error text and no failed gate" % status


def rerun_overlay(ust: dict, jst: dict, cr: str) -> dict:
    """A job in phase `rerunning` reruns units of its current conductor run on the loaded data. The engine keeps
    their live state in `rerun.units` ([{unit, state, started_at, ended_at, attempt, gates_failed}], from each
    unit's manifest at every poll); the archive and the engine's `units_status` still hold the previous attempt
    (failed or invalid). This record is newer than both: a rerun unit shows `running` from its rerun start, then the
    status the engine recorded when the rerun attempt ended. Changes `ust` in place and returns it."""
    rec = jst.get("rerun") if isinstance(jst.get("rerun"), dict) else None
    if jst.get("phase") != "rerunning" or not rec or cr != jst.get("conductor_run"):
        return ust
    for u in rec.get("units") or []:
        if not isinstance(u, dict) or not u.get("unit") or not u.get("started_at"):
            continue
        old = ust.get(u["unit"]) or {}
        prev = old.get("ended_at") or old.get("since") or ""
        if prev and str(prev) > str(u["started_at"]):
            continue                          # the archive already holds something newer than this rerun's start
        base = {"started_at": u["started_at"], "attempt": u.get("attempt"), "rerun": rec.get("n"),
                "was": old.get("status")}
        if u.get("state") == "running":
            ust[u["unit"]] = dict(base, status="running", since=u["started_at"])
        elif u.get("state") in cstatus.FINAL and u.get("ended_at"):
            v = dict(base, status=u["state"], since=u["ended_at"], ended_at=u["ended_at"],
                     gates_failed=u.get("gates_failed") or [])
            if u["state"] in ("failed", "invalid"):
                v["reason"] = cstatus.failure_reason(u["state"], None, u.get("gates_failed"))
            ust[u["unit"]] = v
    return ust


def unit_status_from_archive(state, events) -> dict:
    """unit -> {status, started_at, ended_at, error, gates_failed, saturation_failed, attempt_dir} from an archived
    conductor folder (state.json and events.jsonl) of a run that has ended. A unit that started and never ended is
    `stopped`."""
    out = {}
    for e in events or []:
        u = e.get("unit")
        if not u:
            continue
        r = out.setdefault(u, {})
        if e.get("kind") == "unit_start":
            r["started_at"] = e.get("ts")
            if e.get("attempt_dir"):
                r["attempt"] = os.path.basename(str(e["attempt_dir"]).rstrip("/"))
        elif e.get("kind") == "unit_end":
            r.update(status=e.get("status"), ended_at=e.get("ts"), gates_failed=e.get("gates_failed") or [])
    for s in (state or {}).get("steps") or []:
        for x in s.get("units_result") or []:
            if isinstance(x, dict) and x.get("unit"):
                r = out.setdefault(x["unit"], {})
                r.setdefault("status", x.get("status"))
                for k in ("error", "saturation_failed", "result_status"):
                    if x.get(k) is not None:
                        r[k] = x[k]
                if x.get("gates_failed"):
                    r["gates_failed"] = x["gates_failed"]
                r.setdefault("step", s.get("key"))
                r.setdefault("type", s.get("type"))
        for u in s.get("units") or []:
            if u in out:
                out[u].setdefault("step", s.get("key"))
                out[u].setdefault("type", s.get("type"))
    for u, r in out.items():
        if r.get("started_at") and not r.get("status"):
            r["status"] = "stopped"
    return out


def resolve_plan_tests(path, _depth: int = 0) -> tuple:
    """(test ids, dropped test ids) of a plan file with its `extends` chain resolved the way obench.plan.read_doc
    does (`drop_tests` and `keep_tests` filter the base plan's tests, `tests` adds or replaces by id). (None, [])
    when the chain cannot be read."""
    if _depth > 4:
        return None, []
    try:
        d = yaml.safe_load(Path(path).read_text()) or {}
    except (OSError, yaml.YAMLError):
        return None, []
    own = [t["id"] for t in d.get("tests") or [] if isinstance(t, dict) and t.get("id")]
    if not d.get("extends"):
        return own, []
    base, dropped = resolve_plan_tests(Path(path).parent / d["extends"], _depth + 1)
    if base is None:
        return None, []
    drop = [t for t in d.get("drop_tests") or [] if t in base]
    keep = d.get("keep_tests")
    tests = [t for t in base if t not in drop and (keep is None or t in keep)]
    dropped = dropped + drop + ([t for t in base if t not in drop and t not in keep] if keep is not None else [])
    return tests + [t for t in own if t not in tests], [t for t in dropped if t not in own]


class Publisher:
    def __init__(self, bindings: str, bucket: str, out: str | None = None, region: str | None = None,
                 explain_static: str | None = None, entry: dict | None = None, prefix: str = "data/"):
        self.bind = yaml.safe_load(open(bindings))
        ob = self.own_bindings(entry, self.bind)
        if ob:
            # a campaign with its own bindings: keep the account profiles of the controller's bindings
            own = yaml.safe_load(open(ob)) or {}
            accts = dict(self.bind.get("accounts") or {}, **(own.get("accounts") or {}))
            self.bind = dict(self.bind)
            self.bind.update(own)
            self.bind["accounts"] = accts
        self.entry = entry or {}
        self.prefix = prefix
        self.home = self.campaign_home(self.entry, self.bind["home"])
        self.state_path = Path(self.entry.get("state_path") or self.home / "state" / "campaign-state.json")
        self.status_path = Path(self.entry.get("status_path") or self.home / "www" / "campaign-status.json")
        self.root_home = yaml.safe_load(open(bindings))["home"]
        self.poll_s = float(self.entry.get("poll_s") or 60)
        self.region = region or self.bind.get("region", "us-west-2")
        self.bucket = bucket
        self.out = Path(out) if out else self.home / "mc" / "out"
        self.out.mkdir(parents=True, exist_ok=True)
        self._sessions, self._hash = {}, {}
        self.series = {}          # (run, host) -> {"t": [...], metric: [...]}
        self.domain = {}          # run -> {metric: [[t, v], ...]}
        self.hosts = {}           # run -> (checked_at, [names])
        self.last_key = {}        # (run, host) -> newest chunk key read
        self.results = {}         # run -> {"at": t, "units": {key: {...}}, "etags": {key: etag}, "state": {...}}
        self._explain_at = 0.0
        self._unsent = set()      # documents written locally whose upload has not succeeded yet
        self._explain_missing = []  # tests of the campaign's plans with no explanation (from the last explain build)
        self.explain_static = explain_static
        self._totals = {}         # run -> {"os": docs, "ch": rows} of the round's load, from the dataset manifest
        self._plans = {}          # plan file -> plan_view()
        self._fails = {}          # failure records: archived folders and unit attempt folders read, by (bucket, prefix)

    @staticmethod
    def campaign_home(entry, default) -> Path:
        """The campaign's own home, where its engine writes state/ and www/ (its merged reports among them): the
        registry entry's `home`; else the directory of its `state_path` (<home>/state/campaign-state.json); else the
        bindings' home (the root campaign). An engine instance (D-73) has its own home under instances/<id>/home."""
        if entry and entry.get("home"):
            return Path(entry["home"])
        if entry and entry.get("state_path"):
            d = Path(entry["state_path"]).parent
            return d.parent if d.name == "state" else d
        return Path(default)

    @staticmethod
    def own_bindings(entry, root) -> Path | None:
        """A campaign's own bindings file: <home>/bindings.yaml, or <home>/../bindings.yaml when that one names <home>
        as its home (an engine instance: instances/<id>/bindings.yaml next to instances/<id>/home/). Without it the
        campaign's spec, plans and stacks were read from the controller's code tree."""
        if not entry or not entry.get("home") or Path(entry["home"]).resolve() == Path(root["home"]).resolve():
            return None
        h = Path(entry["home"])
        if (h / "bindings.yaml").exists():
            return h / "bindings.yaml"
        up = h.parent / "bindings.yaml"
        try:
            if up.exists() and Path((yaml.safe_load(open(up)) or {}).get("home") or "").resolve() == h.resolve():
                return up
        except (OSError, yaml.YAMLError):
            return None
        return None

    def spec(self, campaign):
        """The campaign spec in the engine's code tree whose name matches the engine state (read-only)."""
        src = Path(self.bind.get("src") or "")
        for f in sorted(glob.glob(str(src / "campaigns" / "*.yaml"))):
            try:
                d = yaml.safe_load(open(f)) or {}
            except (OSError, yaml.YAMLError):
                continue
            if d.get("name") == campaign:
                return d
        return {}

    @staticmethod
    def plan_roles(spec) -> dict:
        """plan file -> {role: main | post-plan, jobs: [...]}: each job's own plan, and the post-plan it runs after it
        (its own `post_plan`, else the campaign's when the job's kind is listed)."""
        out = {}
        cpp = spec.get("post_plan") if isinstance(spec.get("post_plan"), dict) else {}
        for j in spec.get("jobs") or []:
            if j.get("plan"):
                r = out.setdefault(j["plan"], {"role": "main", "jobs": []})
                r["jobs"].append(j.get("id"))
            pp = j.get("post_plan") or (cpp.get("plan") if j.get("kind") in (cpp.get("kinds") or []) else None)
            if isinstance(pp, dict):
                pp = pp.get("plan")
            if pp:
                r = out.setdefault(pp, {"role": "post-plan", "jobs": []})
                r["jobs"].append(j.get("id"))
        return out

    def explain_doc(self, spec):
        roles = self.plan_roles(spec)
        plans = sorted(roles)
        d = explain_mod.build(self.bind.get("src") or "", plans)
        if (self.bind.get("os") or {}).get("external"):     # D-175: an external domain takes HTTP Basic, not SigV4
            d["request"] = dict(d["request"], os=dict(d["request"]["os"], auth="HTTP Basic over TLS (stripped; "
                                                                               "external OpenSearch domain, D-171)"))
        d["code"] = explain_mod.code_locations(Path(self.bind.get("src") or ""))
        # the workloads-appendix records (tools/workloads_appendix.py --json, generated from the repository at
        # deploy time): facts, conditions per plan, exact templates and rendered texts, answer previews
        static = read_json(self.explain_static) if self.explain_static else None
        cplans = d.get("campaign_plans") or []
        jt = {}
        for j in spec.get("jobs") or []:
            if j.get("plan"):
                jt.setdefault(j["plan"], set()).update((j.get("params") or {}).get("tiers") or [])
        order = ["XS", "S", "M", "L"]
        for cp in cplans:
            cp["tiers"] = sorted(jt.get(cp["file"]) or ([cp["tier"]] if cp.get("tier") else []),
                                 key=lambda t: order.index(t) if t in order else 9)
        if static:
            d.update({k: static[k] for k in ("tests", "queries", "common", "test_plan", "envelope",
                                             "request_record", "preview_label") if k in static})
            d["source"] = static.get("generator")
        for cp in cplans:
            cp.update(roles.get(cp["file"]) or {})
            try:      # the decisions a plan names in its header comments (e.g. D-78, D-80)
                head = [x for x in (Path(self.bind.get("src") or "") / cp["file"]).read_text().splitlines()[:12]
                        if x.startswith("#")]
                cp["decisions"] = sorted(set(re.findall(r"\bD-\d+\b", "\n".join(head))),
                                         key=lambda x: int(x[2:])) or None
                cp["header"] = " ".join(x.lstrip("# ").strip() for x in head if "SPDX" not in x)[:900] or None
            except OSError:
                pass
        d["campaign_plans"] = cplans
        d["campaign"] = spec.get("name")
        # what / why / pass per test (docs/test-purpose.md through the appendix json); a test of a plan this campaign
        # runs with no explanation is listed in `missing` and raised by the truth check
        purpose = (static or {}).get("test_purpose") or {}
        gm = (static or {}).get("gate_meaning") or {}
        d["purpose"] = {tid: dict(p, pass_gates=[{"id": g, "meaning": gm.get(g), "title": cstatus.GATE_TITLES.get(g)}
                                                 for g in p.get("pass_gates") or []])
                        for tid, p in purpose.items()}
        d["missing"] = self.explain_missing(d)
        d["samples"] = {"status": "pending data regeneration",
                        "note": "Sample rows are shown once the regenerated datasets are published."}
        d["generated"] = iso()
        return d

    @staticmethod
    def explain_missing(d) -> list:
        """Tests of the campaign's plans without what, why and pass, or without a test-plan row or test record."""
        out = []
        for cp in d.get("campaign_plans") or []:
            for tid in cp.get("tests") or {}:
                p = (d.get("purpose") or {}).get(tid) or {}
                lack = [k for k in ("what", "why", "pass") if not str(p.get(k) or "").strip()]
                if tid not in (d.get("tests") or {}) and tid not in (d.get("test_plan") or {}):
                    lack.append("test record")
                if lack:
                    out.append({"test": tid, "plan": cp.get("file"), "lacks": lack})
        return out

    @staticmethod
    def job_cruns(jid, js, bind) -> list:
        """Conductor runs of a job: (run id, label, extra). A tune job has one per trial slot, a partitioned quick
        job one per partition (stack and tier); every other job its current conductor run (a restarted job's
        earlier attempts are not shown). extra["stack_run"] names the stack a run is on when it is not the job's."""
        parts = js.get("parts") or js.get("partitions") or js.get("runs_by_partition")
        if isinstance(parts, dict):
            parts = list(parts.values())
        if isinstance(parts, list) and parts:
            out = []
            for p in parts:
                cr = p.get("conductor_run")
                if cr:
                    out.append((cr, "%s@%s" % (p.get("tier") or "-", p.get("stack") or p.get("run") or "-"),
                                {"tier": p.get("tier"), "stack_run": p.get("run") or p.get("stack_run"),
                                 "stack": p.get("stack"), "state": p.get("state"),
                                 "current": p.get("state") not in ("done", "ended", "halted", "failed", "stopped")}))
            return out
        if js.get("kind") == "tune":
            out = []
            cur = (js.get("current_trial") or {}).get("conductor_run")
            for t in list(js.get("trials") or []) + ([js["current_trial"]] if js.get("current_trial") else []):
                if t.get("conductor_run") and t["conductor_run"] not in [x[0] for x in out]:
                    out.append((t["conductor_run"], "slot %s" % t.get("slot"),
                                {"slot": t.get("slot"), "ids": t.get("ids"), "state": t.get("state"),
                                 "failed": t.get("failed"), "skipped": t.get("skipped"),
                                 "current": t["conductor_run"] == cur}))
            return out
        cr = js.get("conductor_run") or (bind.get("stacks", {}).get(js.get("stack")) or {}).get("conductor_run")
        post = js.get("post") or {}
        main = js.get("main_conductor_run")
        sec = js.get("_secondary") or {}
        extra = []
        if sec.get("run") and sec.get("stage") not in ("wait", "missed", "skipped"):
            # D-84: the secondary post-plan on the leased stack, after the engine's post-plan
            live = sec.get("stage") in ("code", "code_wait", "run", "archive")
            extra = [(sec["run"], "secondary post-plan %s (%s)" % (os.path.basename(str(sec.get("plan") or "")),
                                                                    sec.get("rule") or "-"),
                      {"current": live, "state": sec.get("stage"), "secondary": True})]
        if post.get("run") and main and cr == post["run"] and main != cr:
            # a round's post-plan (D-71, D-79, D-80): the main plan's run stays shown (its units are done) next to
            # the post-plan run, which has no archived unit until its first step ends
            return [(main, "main plan", {"current": False, "state": "done"}),
                    (cr, "post-plan %s" % os.path.basename(str(post.get("plan") or "")),
                     {"current": not extra or not extra[0][2]["current"]})] + extra
        return ([(cr, "", {})] if cr else []) + extra

    # ---------------------------------------------------------------- parts (quick jobs: one run per tier and stack)
    UNIT_KINDS = ("round", "repro", "tuned_round", "quick", "adopt", "tune", "addendum")   # addendum: D-124

    def post_tests(self, post) -> list:
        """The tests a round's post-plan reruns, in plan order (its keep_tests, then its own tests)."""
        if not (post or {}).get("plan"):
            return []
        return list(dict.fromkeys(self.plan_view({"plan": post["plan"]}).get("plan_tests") or []))

    @staticmethod
    def post_plan_steps(js, main_state, tests) -> list:
        """A running post-plan's steps before its conductor archives a state file: its tests in plan order, with the
        rounds, units, type and systems of the same steps in the main plan's archived state (the post-plan reruns
        them on the same load). The engine's current step is running; the steps after it are pending."""
        c = js.get("conductor") or {}
        rounds = sorted(int(r) for r in (c.get("rounds") or {}) if str(r).isdigit())
        by = {}
        for x in (main_state or {}).get("steps") or []:
            by.setdefault(x.get("test"), []).append(x)
        out = []
        for t in tests:
            src = [x for x in by.get(t, []) if not rounds or x.get("round") in rounds] or by.get(t, [])
            if src:
                out += [{"key": x.get("key"), "test": t, "round": x.get("round"), "type": x.get("type"),
                         "phase": x.get("phase"), "units": list(x.get("units") or [])} for x in src]
            else:
                out += [{"key": "r%d-%s" % (r, t), "test": t, "round": r,
                         "units": ["r%d-%s-%s" % (r, t, sd) for sd in ("os", "ch")]} for r in rounds or [1]]
        keys = [x["key"] for x in out]
        ci = keys.index(c.get("current")) if c.get("current") in keys else None
        for i, x in enumerate(out):
            x["from_plan"] = True
            if ci is not None and i == ci:
                x["status"] = "running"
                x["started"] = c.get("first_start") if i == 0 else None
            elif ci is None or i > ci:
                x["status"] = "pending"
        return out

    def part_view(self, p, now):
        """One part, normalized: its units with their status decided by the shared rule from the part's own
        conductor liveness (a unit is running only while that conductor is alive with a fresh heartbeat)."""
        units = p.get("units")
        if not isinstance(units, list) or not units:
            us = p.get("units_status")
            units = ([dict(v, unit=k) for k, v in us.items()] if isinstance(us, dict) else
                     us if isinstance(us, list) else [])
        units = [u for u in units if isinstance(u, dict) and u.get("unit")]
        c = dict(p.get("conductor") or {})
        if "alive" not in c:
            c["alive"] = None
        c.setdefault("heartbeat_at", (p.get("progress") or {}).get("written_at") or p.get("observed_at"))
        if p.get("state") in ("ended", "done", "halted", "failed", "stopped") or p.get("ended") or c.get("ended"):
            c["ended"] = True
            c.setdefault("ended_at", p.get("ended"))
            c["reason"] = c.get("reason") or (("halted: %s" % p["halted"]) if p.get("halted") else
                                              "the part ended (%s)" % (p.get("exit") or p.get("state") or "-"))
        evs = []
        for u in units:
            st, en = u.get("started") or u.get("started_at"), u.get("ended") or u.get("ended_at")
            if st:
                evs.append({"kind": "unit_start", "unit": u["unit"], "ts": st})
            if u.get("status") in cstatus.FINAL:
                evs.append({"kind": "unit_end", "unit": u["unit"], "status": u["status"], "ts": en,
                            "gates_failed": u.get("gates_failed"), "error": u.get("error")})
        ust = cstatus.unit_states([u["unit"] for u in units], evs, c, now, self.poll_s)
        meta = {u["unit"]: u for u in units}
        for k, v in ust.items():
            m = meta.get(k) or {}
            v.update({"test": m.get("test") or re.sub(r"^r\d+-|-(%s)$" % cstatus.UNIT_SYSTEMS, "", k),
                      "system": m.get("system") or cstatus.unit_system(k), "side": cstatus.unit_side(k),
                      "system_label": cstatus.SYSTEM_LABEL.get(m.get("system") or cstatus.unit_system(k)),
                      "duration_s": m.get("duration_s"), "attempts": m.get("attempts"), "step": m.get("step")})
        done = sum(1 for v in ust.values() if v["status"] in cstatus.FINAL)
        running = [k for k, v in ust.items() if v["status"] == "running"]
        st = cstatus._ts(p.get("started"))
        eta = p.get("eta_at")
        basis = p.get("eta_basis")
        if not eta and st and p.get("budget_s") and not c.get("ended"):
            eta, basis = iso(max(now, st + float(p["budget_s"]))), "part budget from its start (%d s)" % p["budget_s"]
        return {k: p.get(k) for k in ("id", "tier", "stack", "account", "conductor_run", "budget_s", "started",
                                       "ended", "exit", "state", "observed_at", "progress", "tests", "halted")} | {
            "stack_run": p.get("stack_run") or p.get("run"), "conductor": c, "unit_status": ust,
            "units_total": len(ust), "units_done": done, "running": running,
            "current": (p.get("progress") or {}).get("unit") or (running[0] if running else p.get("current")),
            "eta_at": eta if not c.get("ended") else None, "eta_basis": basis if not c.get("ended") else "finished",
            "report_archived": bool(p.get("report_s3") or p.get("report")),
            "label": "%s@%s" % (p.get("tier") or "-", p.get("stack") or p.get("stack_run") or "-")}

    def quick_parts(self, js, sjob, now):
        """(parts, source) of a partitioned job: the engine status's `parts` when it has them, else the engine
        state's (read-only; the header says the engine fields are pending)."""
        for src, parts in (("engine status", (sjob or {}).get("parts")),
                           ("engine state (engine fields pending)", js.get("parts") or js.get("partitions"))):
            if isinstance(parts, dict):
                parts = list(parts.values())
            if isinstance(parts, list) and parts:
                return [self.part_view(p, now) for p in parts if isinstance(p, dict)], src
        return None, None

    def previous_runs(self, js, sjob, now):
        prev = (sjob or {}).get("previous_runs") or js.get("previous_runs") or []
        out = []
        for r in prev if isinstance(prev, list) else []:
            parts = r.get("parts") or {}
            parts = list(parts.values()) if isinstance(parts, dict) else parts
            out.append({"ended": r.get("ended"), "started": r.get("started"),
                        "parts": [self.part_view(p, now) for p in parts if isinstance(p, dict)]})
        return sorted(out, key=lambda r: r.get("ended") or "", reverse=True)

    def reports_of(self, js, sjob):
        """Merged per-tier reports the engine wrote into the campaign's www directory; published as
        data/<campaign>/reports/<file> and served at reports/<campaign>/<file>."""
        rep = (sjob or {}).get("reports") or js.get("reports") or {}
        out = {}
        for tier, r in (rep.items() if isinstance(rep, dict) else []):
            if not isinstance(r, dict):
                continue
            f = r.get("html")
            ok = bool(f and re.match(r"^[A-Za-z0-9._-]{1,80}\.html$", f) and (self.status_path.parent / f).exists())
            out[tier] = {"counts": r.get("counts"), "wall_s": r.get("wall_s"), "file": f if ok else None,
                         "runs": len(r.get("runs") or [])}
        return out

    def publish_reports(self, camp):
        """Upload each linked report once per change, with every denylisted value replaced first; a report that
        still matches the denylist is not published."""
        errs = []
        for j in camp.get("jobs") or []:
            for tier, r in (j.get("reports") or {}).items():
                f = (r or {}).get("file")
                if not f:
                    continue
                try:
                    txt = (self.status_path.parent / f).read_text()
                except OSError as e:
                    errs.append("report %s: %s" % (f, type(e).__name__))
                    continue
                txt = CONTAINER_ID.sub(REDACTED, deny_sub(txt))
                if denied(txt):
                    errs.append("report %s refused by the denylist" % f)
                    r["file"] = None
                    continue
                h = hashlib.sha256(txt.encode()).hexdigest()
                (self.out / "reports").mkdir(parents=True, exist_ok=True)
                (self.out / "reports" / f).write_text(txt)
                if self._hash.get("report:" + f) != h and self.bucket:
                    self.home_s3().put_object(Bucket=self.bucket, Key="%sreports/%s" % (self.prefix, f),
                                              Body=txt.encode(), ContentType="text/html; charset=utf-8",
                                              CacheControl="no-store", ServerSideEncryption="AES256")
                self._hash["report:" + f] = h
        return errs

    MERGED_DIR = re.compile(r"^[A-Za-z0-9._-]{1,60}$")
    THREESYS = "-3SYS"            # D-429: the engine's three-system round reports beside the merged reports
    NSYS = re.compile(r"-([2-9]|[1-9][0-9])SYS$")   # D-457: a stack's N-system report (D-453), -3SYS included

    @classmethod
    def nsys_data(cls, d: str) -> str | None:
        """D-457: the data file of an N-system report directory <campaign>-<G>-<N>SYS (report-<n>sys.json), or None
        for any other directory."""
        m = cls.NSYS.search(d)
        return "report-%ssys.json" % m.group(1) if m else None
    campaign_ids: tuple = ()      # every registered campaign id, set by MultiPublisher each cycle
    key: str | None = None        # the campaign's key in the dashboard (hub: <deployment>-<campaign>), set by MultiPublisher
    deployment: str | None = None  # the deployment the campaign belongs to (hub mode)
    ended_at: str | None = None   # set by the final publish of a deployment that is torn down (D-109)

    def url_id(self, camp) -> str:
        """The campaign segment of the dashboard URLs (api/<id>/..., reports/<id>/...): its key in a hub, else its id."""
        return str(self.key or camp.get("campaign") or "")

    def merged_dirs(self, camp, st, tiers=()) -> list:
        """Built merged report directories (www/reports/<dir>/index.html + campaign-report.json, in the www of the
        campaign's own home: the controller's home for the root campaign, instances/<id>/home for an engine instance,
        D-73) that belong to this campaign: the directory is named after it (<campaign> or <campaign>-...), or a run
        it merges is on one of this campaign's stacks. A directory named after a registered campaign (the longest
        matching id) belongs to that campaign only, even when another campaign shares one of its stacks. Two
        campaigns with a directory of the same name each read their own (each home, each campaign's key). Newest
        first. `tiers`: the campaign's own report groups (report_groups), whose reports rank as its own (D-150)."""
        cid = str(camp.get("campaign") or "")
        ids = set(self.campaign_ids) | {cid}
        root = Path(self.home) / "www" / "reports"
        mine = set((st.get("stacks") or {}).keys())
        out = []
        for d in sorted(root.glob("*/index.html")) if root.is_dir() else []:
            name = d.parent.name
            if not self.MERGED_DIR.match(name):
                continue
            owner = max((i for i in ids if i and (name == i or name.startswith(i + "-"))), key=len, default=None)
            if owner is not None and owner != cid:
                continue
            rep = read_json(d.parent / "campaign-report.json") or {}
            stacks = set()
            for r in rep.get("runs") or []:
                stacks.add(str(r.get("stack") or ""))
                m = re.search(r"/runs/([^/]+)/conductor/", str(r.get("path") or ""))
                if m:
                    stacks.add(m.group(1))
            if name == cid or name.startswith(cid + "-") or (stacks & mine):
                out.append({"dir": name, "built": iso(d.stat().st_mtime), "path": d.parent,
                            "runs": len(rep.get("runs") or []), "notes": sorted((rep.get("notes") or {}).keys())})
        return sorted(out, key=lambda x: (self.report_rank(cid, x["dir"], tiers), x["built"]), reverse=True)

    # the campaign's own report names, best first: the final report with the latest overlay (D-84 secondary runs,
    # then the H-30 re-derived verdicts), the final report, then the partial reports the same way
    REPORT_ORDER = ("-d84", "-h30", "", "-partial-d84", "-partial-h30", "-partial")
    CLICKSTACK = "-clickstack"

    @classmethod
    def report_rank(cls, cid: str, name: str, tiers=()) -> int:
        """Higher is shown first; reports not named after the campaign rank lowest (then newest first). The
        campaign's own reports are <campaign> and, per report group in `tiers`, <campaign>-<group> (D-117), each in
        the forms of REPORT_ORDER and each with its ClickStack sibling (-clickstack, ranked just below it); any other
        name, a historical group's report among them (D-150), ranks 0 and is never the primary report."""
        cs = name.endswith(cls.CLICKSTACK)
        core = name[:-len(cls.CLICKSTACK)] if cs else name
        for base in [cid] + ["%s-%s" % (cid, t) for t in tiers if t]:
            for k, suf in enumerate(cls.REPORT_ORDER):
                if core == base + suf:
                    return 2 * (len(cls.REPORT_ORDER) - k) - (1 if cs else 0)
        return 0

    @staticmethod
    def report_groups(spec: dict) -> tuple:
        """(own, historical): the report groups of the spec's round and repro jobs, and those only historical jobs
        name (D-150). A job's group is `params.report_group`, else its first `params.tiers` entry (campreport)."""
        def grp(j):
            p = j.get("params") or {}
            return p.get("report_group") or (list(p.get("tiers") or [None])[0])
        jobs = [j for j in spec.get("jobs") or [] if isinstance(j, dict)]
        own = {grp(j) for j in jobs if j.get("kind") in ("round", "tuned_round", "repro")} - {None}
        hist = {grp(j) for j in jobs if j.get("kind") == "historical"} - {None} - own
        return sorted(own), sorted(hist)

    @classmethod
    def historical_group(cls, cid: str, name: str, hist) -> str | None:
        """The historical group whose report a directory holds (<campaign>-<group>[-partial][-clickstack]), else
        None."""
        core = name[:-len(cls.CLICKSTACK)] if name.endswith(cls.CLICKSTACK) else name
        for g in hist:
            if core in ("%s-%s%s" % (cid, g, suf) for suf in cls.REPORT_ORDER):
                return g
        return None

    def publish_merged_reports(self, camp, st):
        """Publish each built merged report of the campaign (merged_dirs) as reports/<campaign>/merged-<dir>.html and
        .json, redacted like the run reports; the campaign header links the newest as "Merged report", together with
        the merged per-tier reports the engine recorded for its jobs (publish_reports)."""
        errs, listing = [], []
        cid = str(camp.get("campaign") or "")
        if not Path(self.home).is_dir():
            errs.append("merged reports of %s: campaign home %s not found" % (cid, self.home))
        own, hist = self.report_groups(self.spec(cid))
        dirs = self.merged_dirs(camp, st, own)
        sup = self.superseded_partials([x["dir"] for x in dirs])
        for x in dirs:
            ent = {"dir": x["dir"], "built": x["built"], "runs": x["runs"], "notes": x["notes"], "source": "built"}
            if x["dir"] in sup:        # D-202: a partial report once the full report of its group exists
                ent["superseded_by"] = sup[x["dir"]]
            hg = self.historical_group(cid, x["dir"], hist)
            if hg:
                ent["historical"] = hg
            # D-121: the answer evidence (an index and one file per round), when the report has it
            ev = [("json", f.name, "application/json", "-" + f.name[:-5]) for f in sorted(x["path"].glob(
                "evidence*.json")) if self.EVIDENCE_FILE.match(f.name)]
            # D-429, D-457: an N-system report (<campaign>-<G>-<N>SYS) carries report-<n>sys.json, not a merged report
            data = self.nsys_data(x["dir"]) or "campaign-report.json"
            for ext, src, ctype, tag in [("html", "index.html", "text/html; charset=utf-8", ""),
                                         ("json", data, "application/json", "")] + ev:
                f = "merged-%s%s.%s" % (x["dir"], tag, ext)
                try:
                    full = src == "index.html"       # the full merged report: its EC2 host table is kept
                    txt = self.redact_report((x["path"] / src).read_text(), ec2=full)
                    if ext == "html":   # the round reports beside it are published under the merged report's name
                        txt = self.ROUND_HREF.sub(lambda m: 'href="merged-%s--%s' % (x["dir"], m.group(1)), txt)
                        txt = self.raw_relink(txt, x["dir"])
                        txt = self.sibling_relink(txt, x["dir"])     # D-432: a -3SYS page's job links
                        txt = txt.replace('href="%s"' % CONCISE_FILE, 'href="%s"' % self.concise_name(x["dir"]))
                    if ext == "html" or src == "evidence.json":     # the evidence files: under the same name
                        txt = re.sub(r'(href="|"file": ")(evidence[A-Za-z0-9._-]*\.json)"',
                                     lambda m: '%smerged-%s-%s"' % (m.group(1), x["dir"], m.group(2)[:-5]
                                                                     + ".json"), txt)
                except OSError as e:
                    errs.append("merged report %s: %s" % (f, type(e).__name__))
                    continue
                hits = denied(txt, ec2=full)
                if hits and not all(x == "64-hex id" for x in hits):   # 64-hex values: decided by redact_report
                    errs.append("merged report %s refused by the denylist" % f)
                    continue
                if not json_kept((x["path"] / src).read_text(), txt):    # D-191: a JSON file stays JSON
                    errs.append("merged report %s refused: not valid JSON after redaction" % f)
                    continue
                h = hashlib.sha256(txt.encode()).hexdigest()
                (self.out / "reports").mkdir(parents=True, exist_ok=True)
                if self._hash.get("report:" + f) != h:
                    self.write_atomic("reports/" + f[:-len(ext) - 1], txt, ext)
                    if self.bucket:
                        self.home_s3().put_object(Bucket=self.bucket, Key="%sreports/%s" % (self.prefix, f),
                                                  Body=txt.encode(), ContentType=ctype, CacheControl="no-store",
                                                  ServerSideEncryption="AES256")
                    self._hash["report:" + f] = h
                if not tag:
                    ent[ext] = "reports/%s/%s" % (self.url_id(camp), f)
                elif src == "evidence.json":
                    ent["evidence"] = "reports/%s/%s" % (self.url_id(camp), f)
            if ent.get("html"):
                ent["rounds"] = self.publish_round_reports(camp, x)
                self.publish_raw_pages(camp, x)
                c = self.publish_concise(camp, x)
                if c:
                    ent["concise"] = c
                listing.append(ent)
        for j in camp.get("jobs") or []:
            for tier, r in (j.get("reports") or {}).items():
                if (r or {}).get("file"):
                    listing.append({"dir": "%s %s" % (j["id"], tier), "built": j.get("ended"), "source": "engine",
                                    "html": "reports/%s/%s" % (self.url_id(camp), r["file"])})
        # D-150: a historical group's report is listed apart and is never the campaign's primary (Full) report
        current = [x for x in listing if not x.get("historical")]
        camp["merged_reports"] = current or None
        camp["historical_reports"] = [x for x in listing if x.get("historical")] or None
        # D-202: a superseded partial report is listed (labelled) but never the primary report, which the Compare
        # view reads
        live = [x for x in current if not x.get("superseded_by")]
        camp["merged_report"] = live[0] if live else None
        return errs

    # D-366: the one-page summaries (obench.report.summary). A campaign's own summary, built by the engine beside its
    # merged reports (www/reports/<campaign>-summary/), and the summaries of several campaigns built on the controller
    # with `obench report --summary ... --publish NAME` (www/summaries/NAME/ in the controller's home).
    SUMMARY_DIR = "-summary"
    SUMMARY_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
    summaries_listing: list | None = None      # the campaign's multi-campaign summaries, for the campaign list row

    def publish_summary_file(self, camp, src: Path, f: str) -> str | None:
        """One summary page published as reports/<campaign>/<f>, redacted like every report; None when it is missing
        or refused."""
        try:
            txt = self.redact_report(src.read_text())
        except OSError:
            return None
        hits = denied(txt)
        if hits and not all(h == "64-hex id" for h in hits):
            return None
        h = hashlib.sha256(txt.encode()).hexdigest()
        if self._hash.get("report:" + f) != h:
            (self.out / "reports").mkdir(parents=True, exist_ok=True)
            self.write_atomic("reports/" + f[:-5], txt, "html")
            if self.bucket:
                self.home_s3().put_object(Bucket=self.bucket, Key="%sreports/%s" % (self.prefix, f), Body=txt.encode(),
                                          ContentType="text/html; charset=utf-8", CacheControl="no-store",
                                          ServerSideEncryption="AES256")
            self._hash["report:" + f] = h
        return "reports/%s/%s" % (self.url_id(camp), f)

    def publish_summaries(self, camp) -> list:
        """D-366: camp["summary"] {html, built, title, check} for the campaign's own summary page, camp["summaries"]
        [{name, html, title, campaigns, built, check}] for every multi-campaign summary that covers this campaign.
        Each page is published under this campaign's report folder (reports/<campaign>/summary.html,
        reports/<campaign>/summary-<name>.html), the path the dashboard already serves; nothing new is served."""
        errs = []
        cid = str(camp.get("campaign") or "")
        camp["summary"], camp["summaries"], self.summaries_listing = None, None, None
        own = Path(self.home) / "www" / "reports" / (cid + self.SUMMARY_DIR)
        if cid and (own / "summary.html").is_file():
            man = read_json(own / "summary.json") or {}
            u = self.publish_summary_file(camp, own / "summary.html", "summary.html")
            if u:
                camp["summary"] = {"html": u, "built": man.get("built"), "title": man.get("title"),
                                   "check": man.get("check")}
            else:
                errs.append("summary of %s refused by the denylist" % cid)
        rows = []
        root = Path(self.root_home) / "www" / "summaries"
        for d in sorted(root.iterdir()) if root.is_dir() else []:
            man = read_json(d / "summary.json") or {}
            if not (self.SUMMARY_NAME.match(d.name) and cid in (man.get("campaigns") or []) and
                    (d / "summary.html").is_file()):
                continue
            f = "summary-%s.html" % d.name
            u = self.publish_summary_file(camp, d / "summary.html", f)
            if not u:
                errs.append("summary %s refused by the denylist" % d.name)
                continue
            rows.append({"name": d.name, "html": u, "title": man.get("title"), "campaigns": man.get("campaigns"),
                         "built": man.get("built"), "check": man.get("check")})
        camp["summaries"] = rows or None
        self.summaries_listing = [{k: r[k] for k in ("name", "html", "title", "campaigns", "built")} for r in rows] \
            or None
        return errs

    PARTIAL = "-partial"

    @classmethod
    def superseded_partials(cls, dirs) -> dict:
        """D-202: {partial dir: full dir} for each `<campaign>[-<tier>]-partial[-d84|-h30][-clickstack]` whose full
        report `<campaign>[-<tier>][-clickstack]` is built too (the job set ended after a restart); nothing is
        deleted, the partial is published labelled superseded."""
        have, out = set(dirs), {}
        for d in dirs:
            cs = d.endswith(cls.CLICKSTACK)
            core = d[:-len(cls.CLICKSTACK)] if cs else d
            i = core.rfind(cls.PARTIAL)
            if i < 0 or core[i + len(cls.PARTIAL):] not in ("", "-d84", "-h30"):
                continue
            fulls = [core[:i] + s + (cls.CLICKSTACK if cs else "") for s in ("-d84", "-h30", "")]
            f = next((x for x in fulls if x in have), None)
            if f:
                out[d] = f
        return out

    ROUND_FILE = re.compile(r"^round-[A-Za-z0-9._-]{1,50}\.html$")
    EVIDENCE_FILE = re.compile(r"^evidence(-[A-Za-z0-9._-]{1,50})?\.json$")
    ROUND_HREF = re.compile(r'href="(round-[A-Za-z0-9._-]{1,50}\.html)')
    RAW_FILE = re.compile(r"^raw-[A-Za-z0-9._-]{1,50}\.html$")
    RAW_HREF = re.compile(r'href="(raw-[A-Za-z0-9._-]{1,50}\.html)')

    @classmethod
    def raw_relink(cls, txt: str, d: str) -> str:
        """D-130: links to the raw-response pages beside a merged report point at their published names."""
        return cls.RAW_HREF.sub(lambda m: 'href="merged-%s--%s' % (d, m.group(1)), txt)

    SIBLING_RAW_HREF = re.compile(r'href="\.\./([A-Za-z0-9._-]{1,60})/(raw-[A-Za-z0-9._-]{1,50}\.html)')

    @classmethod
    def sibling_relink(cls, txt: str, d: str) -> str:
        """D-432: a three-system report (-3SYS) links the raw-response pages of its two merged reports as
        ../<merged dir>/raw-<qid>.html (their place beside it); published, they are merged-<dir>--raw-<qid>.html.
        Any other report is returned unchanged."""
        if not cls.NSYS.search(d):     # D-457: any N-system report, -3SYS included
            return txt
        return cls.SIBLING_RAW_HREF.sub(lambda m: 'href="merged-%s--%s' % (m.group(1), m.group(2)), txt)

    def publish_raw_pages(self, camp, x) -> list:
        """The raw-response pages beside a merged report (raw-<qid>.html and its parts, D-130), published as
        reports/<campaign>/merged-<dir>--raw-<qid>.html, redacted like every report. A page whose name would be too
        long or that the denylist refuses is left out (its links then answer 404). Published pages the report no
        longer has are removed (prune_raw), so a saved link cannot show the bodies of an earlier attempt."""
        out, keep = [], set()
        for p in sorted(x["path"].glob("raw-*.html")):
            f = "merged-%s--%s" % (x["dir"], p.name)
            if not self.RAW_FILE.match(p.name) or len(f) > 80:
                continue
            try:
                txt = self.raw_relink(self.redact_report(p.read_text()), x["dir"])   # a split page links its parts
            except OSError:
                continue
            hits = denied(txt)
            if hits and not all(h == "64-hex id" for h in hits):
                continue
            h = hashlib.sha256(txt.encode()).hexdigest()
            if self._hash.get("report:" + f) != h:
                (self.out / "reports").mkdir(parents=True, exist_ok=True)
                self.write_atomic("reports/" + f[:-5], txt, "html")
                if self.bucket:
                    self.home_s3().put_object(Bucket=self.bucket, Key="%sreports/%s" % (self.prefix, f),
                                              Body=txt.encode(), ContentType="text/html; charset=utf-8",
                                              CacheControl="no-store", ServerSideEncryption="AES256")
                self._hash["report:" + f] = h
            keep.add("reports/" + f)
            out.append("reports/%s/%s" % (self.url_id(camp), f))
        self.prune_raw("reports/merged-%s--raw-" % x["dir"], keep)
        return out

    def prune_raw(self, key_prefix: str, keep: set) -> list:
        """D-130: the published raw-response pages under key_prefix (a path under out/ and a key under the bucket
        prefix) that are not in keep are removed, locally and in the bucket. The bucket is listed only when the kept
        set differs from the last one pruned to, or after a restart. -> the keys removed."""
        gone = []
        d = (self.out / key_prefix).parent
        for f in sorted(d.glob(key_prefix.rsplit("/", 1)[-1] + "*.html")) if d.is_dir() else []:
            k = "%s/%s" % (key_prefix.rsplit("/", 1)[0], f.name)
            if k not in keep and f.is_file():
                f.unlink()
                gone.append(k)
        mark = "rawset:" + key_prefix
        h = hashlib.sha256("\n".join(sorted(keep)).encode()).hexdigest()
        if self.bucket and self._hash.get(mark) != h:
            try:
                s3 = self.home_s3()
                dels = []
                for pg in s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket,
                                                                       Prefix=self.prefix + key_prefix):
                    dels += [{"Key": o["Key"]} for o in pg.get("Contents", [])
                             if o["Key"].endswith(".html") and o["Key"][len(self.prefix):] not in keep]
                for i in range(0, len(dels), 1000):
                    s3.delete_objects(Bucket=self.bucket, Delete={"Objects": dels[i:i + 1000], "Quiet": True})
                gone += [k for k in (o["Key"][len(self.prefix):] for o in dels) if k not in gone]
                self._hash[mark] = h
            except Exception:  # noqa: BLE001  retried on the next pass: the mark is not set
                pass
        for k in gone:
            self._hash.pop("report:" + k.rsplit("/", 1)[-1], None)
            self._hash.pop("idx:" + k, None)
        return gone

    @staticmethod
    def concise_name(d: str) -> str:
        return "merged-%s--%s" % (d, CONCISE_FILE)

    def publish_concise(self, camp, x) -> str | None:
        """The concise view beside a merged report (D-122), published as reports/<campaign>/merged-<dir>--concise.html
        with its links to the full report (index.html#...) pointed at merged-<dir>.html; redacted like every report.
        None when the directory has none (built before D-122) or the page is refused."""
        p = x["path"] / CONCISE_FILE
        f = self.concise_name(x["dir"])
        if not p.is_file() or len(f) > 80:
            return None
        try:
            txt = self.redact_report(p.read_text())
        except OSError:
            return None
        txt = txt.replace('href="index.html', 'href="merged-%s.html' % x["dir"])
        txt = self.sibling_relink(txt, x["dir"])                     # D-432: a -3SYS page's job links
        txt = self.ROUND_HREF.sub(lambda m: 'href="merged-%s--%s' % (x["dir"], m.group(1)), txt)
        txt = re.sub(r'href="(evidence[A-Za-z0-9._-]*\.json)"',           # D-176: the per-item load error lists
                     lambda m: 'href="merged-%s-%s.json"' % (x["dir"], m.group(1)[:-5]), txt)
        hits = denied(txt)
        if hits and not all(h == "64-hex id" for h in hits):
            return None
        h = hashlib.sha256(txt.encode()).hexdigest()
        if self._hash.get("report:" + f) != h:
            (self.out / "reports").mkdir(parents=True, exist_ok=True)
            self.write_atomic("reports/" + f[:-5], txt, "html")
            if self.bucket:
                self.home_s3().put_object(Bucket=self.bucket, Key="%sreports/%s" % (self.prefix, f),
                                          Body=txt.encode(), ContentType="text/html; charset=utf-8",
                                          CacheControl="no-store", ServerSideEncryption="AES256")
            self._hash["report:" + f] = h
        return "reports/%s/%s" % (self.url_id(camp), f)

    def publish_round_reports(self, camp, x) -> list:
        """The round reports a merged report links (round-<run>.html beside its index.html), published as
        reports/<campaign>/merged-<dir>--round-<run>.html, redacted like every report."""
        out = []
        for p in sorted(x["path"].glob("round-*.html")):
            if not self.ROUND_FILE.match(p.name):
                continue
            f = "merged-%s--%s" % (x["dir"], p.name)
            if len(f) > 80:
                continue
            try:
                txt = self.raw_relink(self.redact_report(p.read_text()), x["dir"])
            except OSError:
                continue
            hits = denied(txt)
            if hits and not all(h == "64-hex id" for h in hits):
                continue
            h = hashlib.sha256(txt.encode()).hexdigest()
            if self._hash.get("report:" + f) != h:
                (self.out / "reports").mkdir(parents=True, exist_ok=True)
                self.write_atomic("reports/" + f[:-5], txt, "html")
                if self.bucket:
                    self.home_s3().put_object(Bucket=self.bucket, Key="%sreports/%s" % (self.prefix, f),
                                              Body=txt.encode(), ContentType="text/html; charset=utf-8",
                                              CacheControl="no-store", ServerSideEncryption="AES256")
                self._hash["report:" + f] = h
            out.append("reports/%s/%s" % (self.url_id(camp), f))
        return out

    # ---------------------------------------------------------------- full run reports (report/ folder per group)
    REPORT_KEEP = 5
    REPORT_FILES = re.compile(r"^[A-Za-z0-9._-]{1,80}\.(html|json|md)$")
    HASH_CTX = re.compile(r"(sha-?256|hash|manifest|tree|digest|commit)[^<]{0,60}$", re.I)

    def redact_report(self, txt, ec2=False):
        """Denylisted values replaced in a report: host names and addresses, instance ids; a 64-hex value is kept
        only when the text just before it names it a hash (sha256, tree, manifest...). Account ids and ARNs are kept
        (D-191). ec2: a full merged report (index.html), whose EC2 host table keeps its instance ids (ec2_mask)."""
        hashes = json_hashes(txt) if CONTAINER_ID.search(txt) else set()    # D-204: a JSON report's hash paths
        txt, cells = ec2_mask(txt) if ec2 else (txt, [])
        txt = deny_sub(txt)
        out, last = [], 0
        for m in CONTAINER_ID.finditer(txt):
            keep = m.group(0) in hashes or self.HASH_CTX.search(re.sub(r"<[^>]*>", " ", txt[max(0, m.start() - 200):
                                                                                           m.start()]))
            out.append(txt[last:m.start()] + (m.group(0) if keep else REDACTED))
            last = m.end()
        return ec2_unmask("".join(out) + txt[last:], cells)

    def account_of_bucket(self, bucket):
        for k, a in (self.bind.get("accounts") or {}).items():
            if bucket in (a.get("data_bucket"), a.get("bucket")):
                return k
        return None

    def round_part(self, js, tier: str | None = None) -> list:
        """A round job (one conductor run, no parts) as the single part report_runs lists: its archived run report,
        once the conductor has archived (the job is archiving, tearing down or done). tier: the job's dataset tier
        from the campaign spec (a round job's state has none of its own)."""
        cr, run = js.get("conductor_run"), js.get("run")
        a = (self.bind.get("accounts") or {}).get(js.get("account") or "a") or {}
        bucket = a.get("data_bucket") or a.get("bucket")
        if js.get("kind") not in ("round", "addendum") or not (cr and run and bucket):
            return []
        if js.get("phase") not in ("archiving", "tearing_down", "done", "held"):
            return []
        return [{"id": js.get("kind"), "tier": js.get("tier") or tier or "-", "stack": js.get("stack"), "exit": 0,
                 "state": "done",
                 "ended": js.get("ended"),
                 "report_s3": "s3://%s/runs/%s/conductor/%s/report/index.html" % (bucket, run, cr)}]

    def report_runs(self, js, sjob, tier: str | None = None):
        """Finished runs of a partitioned job, newest first: {run, started, ended, parts:[{id, tier, stack,
        report_s3, exit, state}]}. The current run counts once its parts have archived reports."""
        runs = []
        cur = [p for p in ((sjob or {}).get("parts") or list((js.get("parts") or {}).values())) if isinstance(p, dict)]
        if not cur:
            cur = self.round_part(js, tier)
        prev = (sjob or {}).get("previous_runs") or js.get("previous_runs") or []
        nums = [run_number(r.get("run")) for r in prev if run_number(r.get("run"))]
        if cur and js.get("run_started"):
            runs.append({"started": js["run_started"], "ended": js.get("ended") if js.get("phase") == "done" else None,
                         "parts": cur, "current": True, "n": run_number(((sjob or {}).get("report") or {}).get("run"))
                         or ((max(nums) + 1) if nums else None)})
        for r in prev:
            ps = r.get("parts") or {}
            runs.append({"started": r.get("started"), "ended": r.get("ended"), "n": run_number(r.get("run")),
                         "parts": list(ps.values()) if isinstance(ps, dict) else ps})
        out = []
        for r in runs:
            if not r.get("started"):
                continue
            r["run"] = "run-" + re.sub(r"[-:]", "", r["started"])[:15]
            r["parts"] = [{k: p.get(k) for k in ("id", "tier", "stack", "report_s3", "exit", "state", "ended")}
                          for p in r["parts"] if p.get("report_s3") and p.get("state") in ("ended", "done")]
            if r["parts"]:
                out.append(r)
        out.sort(key=lambda r: r["started"], reverse=True)
        return out[:self.REPORT_KEEP]

    def put_report_file(self, key, body, ctype):
        (self.out / key).parent.mkdir(parents=True, exist_ok=True)
        (self.out / key).write_bytes(body)
        if self.bucket:
            self.home_s3().put_object(Bucket=self.bucket, Key=self.prefix + key, Body=body, ContentType=ctype,
                                      CacheControl="no-store", ServerSideEncryption="AES256")

    def republish_local(self, base) -> bool:
        """A group report this publisher already published (its redacted copy under out/) is published again from
        that copy when its source can no longer be read, for example a stack bucket in an account whose role was
        removed. A restart then keeps every report it showed before instead of reporting it as failed."""
        d = self.out / base
        if not (d / "index.html").is_file():
            return False
        files = [f for f in sorted(d.iterdir())
                 if f.is_file() and self.REPORT_FILES.match(f.name) and f.stat().st_size <= 5_000_000]
        bodies = []
        for f in files:
            txt = f.read_text(errors="replace")
            if denied(txt) and not all(h == "64-hex id" for h in denied(txt)):
                return False
            bodies.append((f.name, txt.encode()))
        for name, body in bodies:
            ct = {"html": "text/html; charset=utf-8", "json": "application/json",
                  "md": "text/markdown; charset=utf-8"}[name.rsplit(".", 1)[1]]
            self.put_report_file(base + name, body, ct)
        return bool(bodies)

    def group_index(self, run, tier, groups, job=None, merged=None):
        """The index of a run with no merged per-tier report of its own: which job and round the run belongs to, the
        campaign's merged report when one is built (a round campaign merges across its rounds, not per run), and the
        report of each test group. The quick-run wording ("not available for this tier") is kept for quick runs."""
        job, esc = job or {}, html.escape
        # this page is served as reports/<campaign>/<run>/<tier>/index.html and the merged reports beside it as
        # reports/<campaign>/<file>, so each link is ../../<file>
        def up(path):
            return "../../" + str(path).rsplit("/", 1)[-1]
        who = ""
        if job.get("id"):
            who = "<p>Job <b>%s</b>%s%s%s.</p>" % (
                esc(str(job["id"])), " (%s)" % esc(str(job["kind"])) if job.get("kind") else "",
                ", round %s" % esc(str(job["round"])) if job.get("round") is not None else "",
                ", stack %s" % esc(str(job["stack"])) if job.get("stack") else "")
        m = merged or {}
        if m.get("html"):
            links = ['<a href="%s" target="_blank" rel="noreferrer"><b>Full report</b></a>' % esc(up(m["html"]))]
            if m.get("concise"):
                links.append('<a href="%s" target="_blank" rel="noreferrer">Concise</a>' % esc(up(m["concise"])))
            for r in m.get("rounds") or []:
                lab = re.search(r"--round-([A-Za-z0-9._-]+)\.html$", r)
                links.append('<a href="%s" target="_blank" rel="noreferrer">Round %s</a>' % (
                    esc(up(r)), esc(lab.group(1) if lab else r.rsplit("/", 1)[-1])))
            head = ("<p>The campaign's merged report (all rounds, %s): %s</p><p>This run's own report of each test "
                    "group:</p>" % (esc(str(m.get("dir") or "-")), " &middot; ".join(links)))
        elif job.get("kind") in (None, "quick"):
            head = "<p>The merged report for this tier is not available; the full report of each test group:</p>"
        else:
            head = ("<p>The campaign's merged report is built when all its rounds have finished. This run's own "
                    "report of each test group:</p>")
        rows = "".join("<li><a href=\"%s/index.html\">%s</a> on stack %s (%s)</li>" % (
            g["id"], g["id"], g["stack"], g.get("exit") or g.get("state") or "-") for g in groups)
        return ("<!DOCTYPE html><html><head><meta charset=\"utf-8\"><title>%s %s</title><style>body{font:13px "
                "system-ui,sans-serif;margin:16px}a{margin-right:4px}</style></head><body><h3>%s, tier %s</h3>%s%s"
                "<ul>%s</ul></body></html>" % (run, tier, run, tier, who, head, rows)).encode()

    def publish_full_reports(self, camp, st, status):
        """Copy the full report/ folder of every finished group of the newest runs (redacted), write a per-tier
        index (the engine's merged report when it exists, else a list of the groups), drop runs past the newest 5,
        and list what exists in camp["report_runs"]."""
        errs, listing = [], []
        sjobs = {j["id"]: j for j in (status or {}).get("jobs") or []}
        spec = self.spec((status or {}).get("campaign") or st.get("campaign"))
        tiers_of = {j.get("id"): j.get("tier") or (spec.get("dataset") or {}).get("tier")
                    for j in spec.get("jobs") or [] if isinstance(j, dict)}
        jobs_of = {j.get("id"): {"id": j.get("id"), "kind": j.get("kind") or (st.get("jobs") or {}).get(
            j.get("id"), {}).get("kind"), "round": j.get("round"), "stack": j.get("stack")}
            for j in spec.get("jobs") or [] if isinstance(j, dict)}
        merged = camp.get("merged_report") if (camp.get("merged_report") or {}).get("source") == "built" else None
        for jid, js in (st.get("jobs") or {}).items():
            runs = self.report_runs(js, sjobs.get(jid), tiers_of.get(jid))
            for r in runs:
                tiers = {}
                for p in r["parts"]:
                    gid = re.sub(r"[^a-z0-9-]", "", str(p.get("id") or "").lower())[:20] or "g"
                    tier = str(p.get("tier") or "-")
                    base = "reports/%s/%s/%s/" % (r["run"], tier, gid)
                    done_key = "rep:" + base
                    if not self._hash.get(done_key):
                        try:
                            b, _, k = p["report_s3"][5:].partition("/")
                            pre = k.rsplit("/", 1)[0] + "/"
                            s3 = self.session(self.account_of_bucket(b) or "a").client("s3")
                            n = 0
                            for o in s3.list_objects_v2(Bucket=b, Prefix=pre).get("Contents", []):
                                name = o["Key"][len(pre):]
                                if not self.REPORT_FILES.match(name) or o["Size"] > 5_000_000:
                                    continue
                                raw = s3.get_object(Bucket=b, Key=o["Key"])["Body"].read().decode("utf-8", "replace")
                                txt = self.redact_report(raw)
                                if denied(txt) and not all(h == "64-hex id" for h in denied(txt)):
                                    errs.append("report %s%s refused by the denylist" % (base, name))
                                    continue
                                if not json_kept(raw, txt):              # D-191: a JSON file stays JSON
                                    errs.append("report %s%s refused: not valid JSON after redaction" % (base, name))
                                    continue
                                ct = {"html": "text/html; charset=utf-8", "json": "application/json",
                                      "md": "text/markdown; charset=utf-8"}[name.rsplit(".", 1)[1]]
                                self.put_report_file(base + name, txt.encode(), ct)
                                n += 1
                            if n or self.republish_local(base):
                                self._hash[done_key] = "1"
                        except Exception as e:  # noqa: BLE001  one report's read error never stops the others
                            if self.republish_local(base):
                                self._hash[done_key] = "1"
                            else:
                                errs.append("report %s: %s: %s" % (base, type(e).__name__, str(e)[:120]))
                    if self._hash.get(done_key):
                        tiers.setdefault(tier, {"groups": []})["groups"].append(
                            {"id": gid, "stack": p.get("stack"), "exit": p.get("exit"), "path": base + "index.html"})
                for tier, t in tiers.items():
                    key = "reports/%s/%s/index.html" % (r["run"], tier)
                    # the engine's merged full report of this run (runs/run-<n>/quick-<tier>/), or of the current
                    # run once the engine has finished it (quick-<tier>/)
                    mdir = self.status_path.parent / "runs" / ("run-%s" % r.get("n")) / ("quick-%s" % tier)
                    if not (mdir / "index.html").exists() and r.get("current") and r.get("ended"):
                        mdir = self.status_path.parent / ("quick-%s" % tier)
                    use_merged = r.get("n") is not None and (mdir / "index.html").exists()
                    if use_merged:
                        raws = set()
                        for f in sorted(mdir.iterdir()):
                            if self.RAW_FILE.match(f.name) and f.stat().st_size < 5e6:
                                raws.add("reports/%s/%s/%s" % (r["run"], tier, f.name))
                            if f.name != "index.html" and self.REPORT_FILES.match(f.name) and f.stat().st_size < 5e6:
                                k2 = "reports/%s/%s/%s" % (r["run"], tier, f.name)
                                raw = f.read_text()
                                b2 = self.redact_report(raw).encode()
                                if not json_kept(raw, b2.decode()):     # D-191: a JSON file stays JSON
                                    errs.append("report %s refused: not valid JSON after redaction" % k2)
                                    continue
                                if self._hash.get("idx:" + k2) != hashlib.sha256(b2).hexdigest():
                                    self.put_report_file(k2, b2, "application/json" if f.suffix == ".json"
                                                         else "text/markdown; charset=utf-8")
                                    self._hash["idx:" + k2] = hashlib.sha256(b2).hexdigest()
                        self.prune_raw("reports/%s/%s/raw-" % (r["run"], tier), raws)
                    body = (self.redact_report((mdir / "index.html").read_text()).encode() if use_merged
                            else self.group_index(r["run"], tier, t["groups"], jobs_of.get(jid), merged))
                    if use_merged and denied(body.decode()) and not all(h == "64-hex id" for h in denied(body.decode())):
                        errs.append("merged report %s refused by the denylist" % key)
                        body = self.group_index(r["run"], tier, t["groups"], jobs_of.get(jid), merged)
                        use_merged = False
                    h = hashlib.sha256(body).hexdigest()
                    if self._hash.get("idx:" + key) != h:
                        self.put_report_file(key, body, "text/html; charset=utf-8")
                        self._hash["idx:" + key] = h
                    t.update(index=key, merged=bool(use_merged))
                if tiers:
                    jv = jobs_of.get(jid) or {}
                    listing.append({"job": jid, "round": jv.get("round"), "kind": jv.get("kind"),
                                    "stack": jv.get("stack"), "run": r["run"], "n": r.get("n"), "started": r["started"],
                                    "ended": r.get("ended"),
                                    "current": bool(r.get("current")), "tiers": tiers})
        listing.sort(key=lambda x: x["started"], reverse=True)
        keep = {x["run"] for x in listing}
        # retention: drop published runs that are no longer among the newest
        if self.bucket:
            try:
                s3 = self.home_s3()
                pre = self.prefix + "reports/"
                for cp in s3.list_objects_v2(Bucket=self.bucket, Prefix=pre, Delimiter="/").get("CommonPrefixes", []):
                    name = cp["Prefix"][len(pre):].rstrip("/")
                    if name.startswith("run-") and name not in keep:
                        objs = [{"Key": o["Key"]} for o in s3.list_objects_v2(Bucket=self.bucket,
                                                                               Prefix=cp["Prefix"]).get("Contents", [])]
                        if objs:
                            s3.delete_objects(Bucket=self.bucket, Delete={"Objects": objs[:1000], "Quiet": True})
                        for k in [k for k in self._hash if name in k]:
                            self._hash.pop(k)
            except Exception as e:  # noqa: BLE001
                errs.append("report retention: %s" % type(e).__name__)
        camp["report_runs"] = listing
        camp["report_status"] = self.report_status(st, status, listing)
        rs = camp["report_status"]
        if rs and rs.get("state") == "failed":
            camp.setdefault("alerts", []).append({"t": iso(), "job": rs["job"], "kind": "report_failed", "level": "alert",
                                                  "text": "report failed for %s: %s" % (rs["run"], rs.get("error"))})
        return errs

    REPORT_BUDGET_S = 900      # from the last group's end to a published report

    def report_status(self, st, status, listing):
        """The report step of the newest run of a partitioned job: waiting for groups (N/M), building (engine step,
        or derived: groups ended, files not yet archived), publishing (archived, not yet published here), ready
        (every finished group's report and each tier index published), failed (engine error, or past the budget)."""
        sjobs = {j["id"]: j for j in (status or {}).get("jobs") or []}
        now = time.time()
        for jid, js in (st.get("jobs") or {}).items():
            sj = sjobs.get(jid) or {}
            parts = sj.get("parts") or js.get("parts")
            parts = list(parts.values()) if isinstance(parts, dict) else parts
            if not parts or not js.get("run_started"):
                continue
            run = "run-" + re.sub(r"[-:]", "", js["run_started"])[:15]
            ended = [p for p in parts if p.get("state") in ("ended", "done") or p.get("ended")]
            out = {"job": jid, "run": run, "groups_done": len(ended), "groups": len(parts), "tiers": {}}
            eng = sj.get("report") or js.get("report") or {}
            if len(ended) < len(parts):
                if not ended:
                    return dict(out, state="tests running")
                return dict(out, state="waiting for groups",
                            text="waiting for groups (%d/%d finished)" % (len(ended), len(parts)))
            last = max(cstatus._ts(p.get("ended")) or 0 for p in ended)
            out["since"] = iso(last) if last else None
            pub = next((x for x in listing if x["run"] == run), None)
            want = {p.get("tier") for p in parts}
            published = {t: v for t, v in ((pub or {}).get("tiers") or {}).items()}
            if eng.get("state") in ("failed", "error") or eng.get("error"):
                return dict(out, state="failed", error=eng.get("error") or eng.get("state"), step=eng.get("step"))
            if pub and set(published) >= want and all(
                    len(v["groups"]) == sum(1 for p in parts if p.get("tier") == t) for t, v in published.items()):
                out["tiers"] = {t: {"index": v["index"], "merged": v.get("merged")} for t, v in published.items()}
                return dict(out, state="ready", ready_at=iso(), text="ready")
            archived = all(p.get("report_s3") for p in parts)
            el = now - last if last else 0
            if el > self.REPORT_BUDGET_S:
                return dict(out, state="failed", elapsed_s=round(el),
                            error="no published report %d s after the last group ended (budget %d s)" % (
                                el, self.REPORT_BUDGET_S))
            if eng.get("state") in ("building", "merging", "rendering", "uploading"):
                return dict(out, state="building", step=eng.get("step") or eng.get("state"), elapsed_s=round(el),
                            source="engine")
            if not archived or eng.get("state") == "pending":
                return dict(out, state="building", elapsed_s=round(el), step=None,
                            source="derived: groups ended, reports not yet archived")
            return dict(out, state="publishing", elapsed_s=round(el), source="publisher",
                        text="publishing to the dashboard")
        return None

    # ---------------------------------------------------------------- AWS (read-only calls only)
    def session(self, acct_key):
        if acct_key not in self._sessions:
            import boto3
            prof = (self.bind.get("accounts", {}).get(acct_key) or {}).get("profile")
            self._sessions[acct_key] = boto3.Session(profile_name=prof, region_name=self.region)
        return self._sessions[acct_key]

    def home_s3(self):
        acct = (self.bind.get("controller") or {}).get("account") or next(iter(self.bind.get("accounts") or {"a": 0}))
        return self.session(acct).client("s3")

    # ---------------------------------------------------------------- engine files
    def engine_files(self):
        st = self.read_last_good(self.state_path, "state")
        status = self.read_last_good(self.status_path, "status")
        sec = self.secondary()
        rec = self.recovery()
        for jid, js in (st.get("jobs") or {}).items():
            x = (sec.get("jobs") or {}).get(jid)
            if isinstance(js, dict) and isinstance(x, dict) and js.get("kind", "round") in (
                    sec.get("kinds") or ["round", "repro"]):
                js["_secondary"] = dict(x, rule=sec.get("rule"), plan=sec.get("plan"))
            r = (rec.get("jobs") or {}).get(jid)
            if isinstance(js, dict) and isinstance(r, dict):
                js["_recovery"] = r
        return st, status

    def read_last_good(self, path, what) -> dict:
        """A JSON file the engine rewrites (atomically, but possibly half-written by an older writer or mid-copy):
        read it, retry once after a short pause, and keep the last good snapshot when it still does not parse; the
        age of a snapshot in use is reported in `stale_inputs`."""
        good = self.__dict__.setdefault("_last_good", {})
        for k in range(2):
            try:
                with open(path, encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d, dict):
                    good[what] = (d, time.time())
                    self.__dict__.setdefault("stale_inputs", {}).pop(what, None)
                    return d
            except FileNotFoundError:
                break
            except (OSError, ValueError):
                pass
            if k == 0:
                time.sleep(0.2)
        if what in good:
            self.__dict__.setdefault("stale_inputs", {})[what] = {"path": str(path), "since": iso(good[what][1])}
            return json.loads(json.dumps(good[what][0]))
        return {}

    # ---------------------------------------------------------------- recoveries (engine record or recovery file)
    def recovery_path(self) -> Path:
        cid = str(self.entry.get("id") or (read_json(self.state_path) or {}).get("campaign") or "")
        return Path(self.root_home) / "overlays" / "recovery" / ("%s.json" % cid)

    def recovery(self) -> dict:
        """Reruns of a halted job's units on its loaded data and the resume of its conductor, from the file a recovery
        job on the controller writes (read-only on the clients): {jobs: {job id: {stack, run, reason, updated,
        reachable, last_seen, units: [{unit, attempt, state, started_at, ended_at}], resume: {result, at, note}}}}.
        A job of an engine with rerun support carries the same record in its state (`rerun`)."""
        d = read_json(self.recovery_path())
        return d if isinstance(d, dict) else {}

    KNOWN_PHASES = ("pending", "queued", "deploying", "waiting_ready", "checking", "preparing", "ready", "running",
                    "trials", "recovering", "rerunning", "reporting", "archiving", "tearing_down", "teardown_unverified",
                    "aborting", "held", "halted", "done", "failed_deploy", "rejected", "waiting_input")

    def phase_label(self, js) -> str:
        """The label shown for a job: `recovering` while its failed units are rerun (engine phase `rerunning`, or
        halted with an active recovery record); a phase this publisher does not know is shown as it is."""
        ph = str(js.get("phase") or "unknown")
        try:
            rv = cstatus.recovery_view(js, js.get("_recovery"), time.time())
        except Exception:  # noqa: BLE001
            rv = None
        if rv and rv["state"] != "resumed" and ph in ("halted",) + cstatus.RERUN_PHASES:
            return rv["label"]
        if rv and rv["state"] == "resumed" and ph in ("halted",) + cstatus.RERUN_PHASES:
            return "recovering: resumed, waiting for the engine"
        return ph if ph in self.KNOWN_PHASES else "%s (unknown phase)" % ph[:40]

    def recovery_doc(self, js):
        try:
            rv = cstatus.recovery_view(js, js.get("_recovery"), time.time())
        except Exception as e:  # noqa: BLE001
            return {"state": "unknown", "label": "recovery record unreadable: %s" % type(e).__name__}
        if not rv:
            return None
        out = dict(rv, end=iso(rv["end"]) if rv.get("end") else None)
        out["units"] = [dict(u, eta=iso(u["eta"]) if u.get("eta") else None) for u in rv["units"]]
        return scrub(out)

    # ---------------------------------------------------------------- D-84 secondary post-plans (overlay file)
    def secondary_path(self) -> Path:
        cid = str(self.entry.get("id") or (read_json(self.state_path) or {}).get("campaign") or "")
        return Path(self.root_home) / "overlays" / "postplans" / ("%s.json" % cid)

    def secondary(self) -> dict:
        """A second post-plan a no-LLM job runs on a round's stack while the stack is leased to it (D-84), from the
        file that job writes: {rule, plan, estimate_h, kinds, steps: {round index: [{key, test, units}]},
        jobs: {job id: {stage, run, stack, leased, ended, note, units: {unit: {status, started_at, ended_at}}}}}."""
        d = read_json(self.secondary_path())
        return d if isinstance(d, dict) else {}

    def env_of(self, run):
        """A stack's env.json: in this campaign's home, else in the controller home (a leased stack)."""
        for h in (self.home, Path(self.root_home)):
            e = read_json(h / "stacks" / run / "env.json")
            if e:
                return e
        return None

    def stacks_in_use(self, st, status):
        """run -> {account, env, jobs, down} for every stack the engine knows, partitions on leased stacks too."""
        out = {}
        down = {s["run"]: s.get("down") for s in status.get("stacks", [])}
        for jid, js in (st.get("jobs") or {}).items():
            runs = [js.get("run")] + [x[2].get("stack_run") for x in self.job_cruns(jid, js, self.bind)]
            for run in [r for r in dict.fromkeys(runs) if r]:
                env = self.env_of(run)
                if not env:
                    continue
                o = out.setdefault(run, {"account": js.get("account") or env.get("account"), "env": env, "jobs": [],
                                         "down": down.get(run) or (st.get("stacks", {}).get(run) or {}).get("down")})
                if jid not in o["jobs"]:
                    o["jobs"].append(jid)
        return out

    # ---------------------------------------------------------------- views
    def campaign_doc(self, st, status):
        jobs = []
        sjobs = {j["id"]: j for j in status.get("jobs", [])}
        sj_spec = {j["id"]: j for j in self.spec(status.get("campaign") or st.get("campaign")).get("jobs", [])}
        for jid, js in (st.get("jobs") or {}).items():
            j = dict(sjobs.get(jid) or {"id": jid, "kind": js.get("kind"), "phase": js.get("phase")})
            held = (sjobs.get(jid) or {}).get("held") or js.get("held") or {}
            held = held if isinstance(held, dict) else {}
            run = js.get("run")
            rec = None
            if run:
                rec = read_json(self.home / "stacks" / run / ("record-%s.json" % jid))
            env = self.env_of(run) if run else None
            j.update({
                "history": js.get("history", [])[-40:], "started": js.get("started"), "ended": js.get("ended"),
                "code_hash": js.get("code_hash"), "conductor_run": js.get("conductor_run"),
                "rounds": (js.get("conductor") or {}).get("rounds"),
                "conductor_state": (js.get("conductor") or {}).get("state"),
                "steps_done": (js.get("conductor") or {}).get("steps_done"),
                "steps": (js.get("conductor") or {}).get("steps"),
                "guards": scrub(js.get("guards")),
                "az_id": (env or {}).get("az_id") or (rec or {}).get("az_id"),
                "topology": (env or {}).get("topology"),
                "types": {"os": ((env or {}).get("os") or {}).get("instance_type"),
                          "ch": ((env or {}).get("ch") or {}).get("instance_type"),
                          "client": ((env or {}).get("client_spec") or {}).get("instance_type")} if env else None,
                "ch_tag": ((env or {}).get("ch") or {}).get("tag"),
                "loader_setting": scrub((rec or {}).get("loader_setting")),
                "code_commit": (rec or {}).get("code_commit"),
                "manifest_sha256": ((rec or {}).get("dataset") or {}).get("manifest_sha256"),
                "has_record": rec is not None,
                "conductor_runs": [x[0] for x in self.job_cruns(jid, js, self.bind)],
                "secondary_post_plan": {k: (js.get("_secondary") or {}).get(k) for k in (
                    "rule", "plan", "stage", "run", "leased", "run_started", "ended", "note", "error")}
                if js.get("_secondary") else None,
                "recovery": self.recovery_doc(js),
                "phase_label": self.phase_label(js),
                "trials": [dict(x[2], conductor_run=x[0]) for x in self.job_cruns(jid, js, self.bind)]
                if js.get("kind") == "tune" else None,
                "run_started": js.get("run_started"),
                "partitions": [dict(x[2], conductor_run=x[0], label=x[1]) for x in self.job_cruns(jid, js, self.bind)]
                if (js.get("partitions") or js.get("runs_by_partition")) else None,
                "tiers": js.get("tiers") or ([js["tier"]] if js.get("tier") else None),
                "hold_reason": held.get("reason") or js.get("hold_reason") or
                ((js.get("note") or "") if js.get("phase") == "held" else None),
                "held_since": held.get("since"),
                "attempt": js.get("attempt"),
                # D-196: the attempt runs after an automatic restart (shown with the job's attempt)
                **({"attempt_note": redact_text(str(rec["attempt_note"]))[:500]}
                   if (rec or {}).get("attempt_note") else {}),
                **self.failures_view(js),
                **self.plan_view(sj_spec.get(jid) or {}),
                "observed_at": (sjobs.get(jid) or {}).get("observed_at") or status.get("checked")
                or status.get("generated_at"),
                "conductor_live": cstatus.conductor_view(dict(sjobs.get(jid) or {}, phase=js.get("phase"),
                                                              observed_at=(sjobs.get(jid) or {}).get("observed_at")
                                                              or status.get("checked")), time.time(), self.poll_s),
                "progress_live": (sjobs.get(jid) or {}).get("progress") if isinstance(
                    (sjobs.get(jid) or {}).get("progress"), dict) else None,
            })
            j.pop("partitions", None)
            parts, psrc = self.quick_parts(js, sjobs.get(jid), time.time())
            if parts is not None:
                j.update({"parts": parts, "parts_source": psrc,
                          "units": sum(p["units_total"] for p in parts),
                          "units_done": sum(p["units_done"] for p in parts),
                          "current": ", ".join("%s %s" % (p["label"], p["current"]) for p in parts
                                               if p["current"] and not p["conductor"].get("ended")) or None})
            j["previous_runs"] = self.previous_runs(js, sjobs.get(jid), time.time()) or None
            j["reports"] = self.reports_of(js, sjobs.get(jid)) or None
            j["quick_notes"] = (sjobs.get(jid) or {}).get("quick_notes") or None    # expected quick-mode readings
            j["stack_states"] = {k: {"state": v.get("state")} for k, v in ((sjobs.get(jid) or {}).get("leases")
                                                                         or {}).items()} or None
            j["history_label"] = self.history_label(js, j)
            sjob = sj_spec.get(jid) or {}
            if sjob.get("kind") == "historical":     # D-150: listed with its record, never as pending or running
                rec = sjob.get("record") or {}
                j.update(kind="historical", phase="historical", held=None, hold_reason=None, historical=rec,
                         history_label={"label": "historical", "at": js.get("ended") or js.get("phase_since"),
                                        "why": cstatus.historical_note(rec)})
            jobs.append(j)
        spec = self.spec(status.get("campaign") or st.get("campaign"))
        sj = {j["id"]: j for j in spec.get("jobs", [])}
        for j in jobs:
            s = sj.get(j["id"]) or {}
            j["estimate_h"] = s.get("estimate_h") or spec.get("estimate_h")
            j["needs"] = list(s.get("needs") or []) + list(s.get("run_needs") or []) + list(s.get("loader_from") or [])
            j["plan"] = s.get("plan")
        cp = self.etas(spec, st, jobs)
        truth = read_json(self.truth_path) if getattr(self, "truth_path", None) else None
        return scrub({
            "truth": truth, "dashboard_id": self.key, "deployment": self.deployment, "ended_at": self.ended_at,
            "campaign": status.get("campaign") or st.get("campaign"), "engine_checked": status.get("checked"),
            "campaign_eta": cp, "poll_s": self.poll_s,
            "generated_at": status.get("generated_at") or status.get("checked"),
            "spec_hash": st.get("spec_hash"), **self.spend(st, status),
            "jobs": jobs, "alerts": status.get("alerts", []), "frozen": st.get("frozen", {}),
            "capacity": status.get("capacity"), "signals": st.get("signals", {}), "created": st.get("created")})

    @staticmethod
    def spend(st, status) -> dict:
        """Spend of this campaign: each stack from the later of its creation and the campaign's first use of it
        (cstatus.stack_spend), plus the controller share the engine status carries (its total minus its stacks)."""
        stacks, total = cstatus.stack_spend(st, time.time())
        eng_stacks = sum(float(x.get("spend_usd") or 0) for x in status.get("stacks") or [])
        ctl = max(0.0, float(status.get("spend_usd") or 0) - eng_stacks)
        return {"spend_usd": round(total + ctl, 2), "stacks": stacks, "spend_controller_usd": round(ctl, 2),
                "spend_basis": "deployed hours x list price per stack, counted from the later of the stack's creation "
                               "and this campaign's first job on it, plus the controller"}

    @staticmethod
    def failures_view(js) -> dict:
        """The job's engine failures split by attempt: those since the current attempt started are current (the
        newest is shown with its time and attempt); older ones belong to superseded attempts and are only counted."""
        start = js.get("run_started") or js.get("phase_since") or ""
        fs = [f for f in js.get("failures") or [] if isinstance(f, dict)]
        cur = [f for f in fs if str(f.get("t") or "") >= start] if js.get("run_started") else []
        att = js.get("attempt")
        last = cur[-1] if cur else None
        return {"latest_failure": {"t": last.get("t"), "why": str(last.get("why") or "")[-300:], "attempt": att}
                if last else None,
                "failures_current": len(cur), "failures_superseded": len(fs) - len(cur),
                "superseded_attempts": [{"attempt": i + 1, "conductor_run": a.get("conductor_run"),
                                         "ended": a.get("ended"), "label": "superseded",
                                         "state": (a.get("conductor") or {}).get("state") or a.get("from_phase"),
                                         "why": ((a.get("conductor") or {}).get("halted") or {}).get("reason")
                                         or a.get("reason") or "restarted on newer code or plan"}
                                        for i, a in enumerate(js.get("aborted") or []) if isinstance(a, dict)],
                # D-80: post-plans replaced by a newer one (their attempts are kept, not current)
                "superseded_post_plans": [{"conductor_run": p.get("run"), "plan": p.get("plan"),
                                           "ended": p.get("ended"), "state": p.get("state"),
                                           "label": "superseded (%s)" % p.get("superseded")}
                                          for p in js.get("post_history") or [] if isinstance(p, dict)
                                          and p.get("superseded")] or None}

    @staticmethod
    def history_label(js, j) -> dict | None:
        """A held job whose run had halted (the operator kept it from continuing, e.g. the rehearsal under D-78) is
        history: shown under History / superseded with its date, never as a current failure. A current job that
        halts stays current: its failure is the news."""
        c = js.get("conductor") or {}
        halted = c.get("halted") if isinstance(c.get("halted"), dict) else None
        held = js.get("held") or j.get("held_since")
        if held and (js.get("phase") in HISTORY_PHASES or halted):
            return {"label": "halted", "at": (halted or {}).get("at") or js.get("phase_since"),
                    "why": failure_text((halted or {}).get("reason")) or j.get("note") or js.get("phase")}
        return None

    def plan_view(self, sjob) -> dict:
        """Plan name, the tests it runs (when the plan lists them) and the decision that scoped it, for the
        matrix's "not in plan" cells."""
        f = sjob.get("plan")
        if not f:
            return {}
        if f in self._plans:
            return self._plans[f]
        out = {"plan_name": Path(f).stem}
        try:
            txt = (Path(self.bind.get("src") or "") / f).read_text()
            d = yaml.safe_load(txt) or {}
            out["plan_name"] = d.get("name") or out["plan_name"]
            if d.get("keep_tests") is not None:
                out["plan_tests"] = list(d["keep_tests"]) + [t["id"] for t in d.get("tests") or [] if t.get("id")]
            elif d.get("extends") or d.get("drop_tests"):
                tests, dropped = resolve_plan_tests(Path(self.bind.get("src") or "") / f)
                if tests is not None:
                    out["plan_tests"] = tests
                if dropped:
                    out["plan_dropped"] = dropped
            head = "\n".join(x for x in txt.splitlines()[:6] if x.startswith("#"))
            m = re.search(r"\((D-\d+)\)", head)
            if m:
                out["plan_decision"] = m.group(1)
        except (OSError, yaml.YAMLError, TypeError, KeyError):
            pass
        self._plans[f] = out
        return out

    # ---------------------------------------------------------------- ETA (obench.campaign.status.eta)
    def load_totals(self, run, acct, env, spec, job=None):
        """OpenSearch documents and ClickHouse rows of one round's load, from the tier's dataset manifest in S3. D-311:
        a W2 job (`params.workload: w2`) loads its one table from the spec's `dataset.w2_tiers` manifest (`rows.w2`)."""
        if run in self._totals:
            return self._totals[run]
        ds = spec.get("dataset") or {}
        jp = (job or {}).get("params") or {}
        w2 = jp.get("workload") == "w2"
        tier = (list(jp.get("tiers") or []) or [ds.get("tier")])[0] if w2 else ds.get("tier")
        pfx = (ds.get("w2_tiers" if w2 else "tiers") or {}).get(tier)
        tot = None
        if pfx:
            s3 = self.session(acct).client("s3")
            m = json.loads(s3.get_object(Bucket=env.get("data_bucket") or env["bucket"],
                                         Key=pfx.rstrip("/") + "/manifest.json")["Body"].read())
            r = m.get("rows") or {}
            # every system loads the logs and the spans once (OS-OPT, and each ClickHouse schema); a W2 job its table
            n = int(r.get("w2", 0)) if w2 else int(r.get("logs", 0)) + int(r.get("spans", 0))
            tot = {"os": n, "ch": n, "cs": n}
        self._totals[run] = tot
        return tot

    def ch_rate(self):
        """ClickHouse rows/s at the frozen setting, from the sweep record: this campaign's own, else the controller
        home's (a campaign whose spec carries settings frozen by another campaign's sweep, D-83)."""
        homes = [self.home] + ([Path(self.root_home)] if Path(self.root_home) != self.home else [])
        for p in [x for h in homes for x in sorted(glob.glob(str(h / "stacks" / "*" / "sweep" / "sweep-ch.json")))]:
            d = read_json(p) or {}
            best = (d.get("setting") or {}).get("step") or d.get("best")
            for x in d.get("steps") or []:
                if x.get("step") == best and x.get("rows_per_s"):
                    return float(x["rows_per_s"])
        return 0.0

    def measured(self, view, js, spec, job=None):
        """Measured projection of a round whose current unit is the bulk load (OpenSearch loads first): the domain's
        searchable documents against the load's total, at the rate of the last 15 minutes."""
        c = js.get("conductor") or {}
        run = js.get("run")
        if view["kind"] not in cstatus.POST_LOAD_SHARE or "TC-ING-01" not in str(c.get("current") or "") or not run:
            return None
        env = self.env_of(run)
        docs = [p for p in (self.domain.get(run) or {}).get("SearchableDocuments") or [] if p[1] is not None]
        if not env or len(docs) < 3:
            return None
        tot = self.load_totals(run, js.get("account") or env.get("account"), env, spec, job)
        if not tot:
            return None
        recent = [p for p in docs if p[0] >= docs[-1][0] - 900]
        rate = (recent[-1][1] - recent[0][1]) / max(1, recent[-1][0] - recent[0][0]) if len(recent) >= 2 else 0
        left = max(0.0, tot["os"] - docs[-1][1])
        if left <= tot["os"] * 0.001:
            left, rate = 0.0, 1.0
        return cstatus.load_projection(view, time.time(), left, rate, tot["ch"], self.ch_rate())

    def etas(self, spec, st, jobs):
        """ETA of every job with its basis, and the campaign ETA on the critical path (one rule with the engine)."""
        sj = {j["id"]: j for j in spec.get("jobs", [])}
        order = {k: i for i, k in enumerate(sj)}
        now, views, ms = time.time(), [], {}
        jobs.sort(key=lambda x: order.get(x["id"], 999))     # spec order: dependencies come first
        jss = st.get("jobs") or {}
        for j in jobs:
            v = cstatus.job_view(dict(sj.get(j["id"]) or {"id": j["id"], "kind": j.get("kind")}), spec)
            sec = self.secondary()
            if sec and v["kind"] in (sec.get("kinds") or ["round", "repro"]):
                cstatus.add_secondary(v, (jss.get(j["id"]) or {}).get("_secondary"), sec, now)
            jsr = jss.get(j["id"]) or {}
            rv = cstatus.recovery_view(jsr, jsr.get("_recovery"), now)
            if rv:
                cstatus.add_recovery(v, jsr, rv, now)
            views.append(v)
            try:
                ms[j["id"]] = self.measured(v, jss.get(j["id"]) or {}, spec, sj.get(j["id"]))
            except Exception:  # noqa: BLE001  no measured progress: the plan estimate stands
                ms[j["id"]] = None
        etas, views = cstatus.campaign_etas(views, jss, now, measured=ms, stacks=self.stack_info(sj, st))
        vb = {v["id"]: v for v in views}
        for j in jobs:
            t, basis = etas[j["id"]]
            m = ms.get(j["id"])
            j["current_detail"] = m.get("basis") if m else sweep_detail((jss.get(j["id"]) or {}).get("progress"))
            j["eta_utc"] = iso(t) if t else None
            j["eta_basis"] = basis
            j.pop("eta_vancouver", None)
            j["needs"] = vb[j["id"]]["deps"]
            j["waits_for_stack_of"] = vb[j["id"]].get("slot_after")
        self._eta_state = {"etas": etas, "views": vb, "ms": ms, "jss": jss, "now": now, "spec": spec}
        cp = cstatus.critical_path(views, etas)
        cp["eta_utc"] = iso(cp["eta"]) if cp.get("eta") else None
        cp.pop("eta", None)
        return cp

    def stack_info(self, sj, st) -> dict:
        """campaign_etas() stack info: each job's account pool, whether it deploys a new stack, and its teardown."""
        out = {}
        for jid, j in sj.items():
            sb = (self.bind.get("stacks") or {}).get(j.get("stack")) or {}
            run = sb.get("run_id")
            up = bool(run and run in (st.get("stacks") or {}) and not st["stacks"][run].get("down"))
            out[jid] = {"pool": sb.get("account"), "new": not sb.get("existing") and not up,
                        "teardown": bool(j.get("teardown", True))}
        return out

    # ---------------------------------------------------------------- per-test start and end (status.round_schedule)
    TYPICAL_EVERY_S = 3600

    def mirror_durations(self) -> dict:
        """(test, system) -> [seconds] of finished tier-M units in the controller's results mirror (other campaigns'
        archived rounds), read at most hourly, read-only."""
        if time.time() - getattr(self, "_mirror_at", 0) < self.TYPICAL_EVERY_S:
            return self._mirror_dur
        out = {}
        for lock in glob.glob(str(Path(self.root_home) / "results-mirror" / "*" / "runs" / "*" / "conductor" / "*" /
                                  "versions.lock.json")):
            run = Path(lock).parent
            if str(((read_json(lock) or {}).get("plan") or {}).get("tier")) != "M":
                continue
            for m in run.glob("r*-*/manifest.json"):
                d = read_json(m) or {}
                atts = d.get("attempts") or []
                a = next((x for x in atts if x.get("attempt") == d.get("current")), atts[-1] if atts else {})
                if a.get("status") != "done" or not a.get("started") or not a.get("ended"):
                    continue
                sec = cstatus._ts(a["ended"]) - cstatus._ts(a["started"])
                if sec > 0:
                    out.setdefault((a.get("test") or "-".join(m.parent.name.split("-")[1:-1]),
                                    a.get("system") or m.parent.name.rsplit("-", 1)[-1]), []).append(sec)
        self._mirror_dur, self._mirror_at = out, time.time()
        return out

    def plan_seconds(self, plan_rel) -> dict:
        """(test, "*") -> seconds from a plan's own duration parameters (duration_s, hold_s, measure_s, budget_s)."""
        cache = self.__dict__.setdefault("_plan_secs", {})
        if plan_rel in cache:
            return cache[plan_rel]
        out = {}
        try:
            from obench.plan import read_doc
            doc = read_doc(str(Path(self.bind.get("src") or "") / plan_rel))
            tier = str(doc.get("tier") or "M")
            for t in doc.get("tests") or []:
                p = t.get("params") or {}
                b = p.get("budget_s")
                b = b.get(tier) if isinstance(b, dict) else b
                sec = p.get("duration_s") or p.get("hold_s") or b
                if isinstance(sec, (int, float)) and sec > 0:
                    out[(t["id"], "*")] = float(sec)
        except Exception:  # noqa: BLE001  without the plan reader the measured and default durations stand
            out = {}
        cache[plan_rel] = out
        return out

    def planned_steps(self, plan_rel, round_no, role) -> list:
        """The steps the conductor will run for a plan on one fresh stack (obench.select.build_steps with the
        round index), for a round or post-plan that has not started; cached per plan and round."""
        cache = self.__dict__.setdefault("_planned", {})
        k = (plan_rel, round_no, role)
        if k not in cache:
            try:
                from obench import catalog as catalog_mod
                from obench import plan as plan_mod
                from obench.cli import executor_types
                from obench.select import Selection, build_steps
                src = Path(self.bind.get("src") or "")
                cat = catalog_mod.load(str(src / "queries" / "catalog"))
                plan = plan_mod.load(str(src / plan_rel), cat, executor_types())
                cache[k] = [{"key": s.key, "test": s.test.id, "role": role, "units": s.units()} for s in build_steps(
                    plan, Selection(round_index=round_no, reuse_load=role == "post"))]
            except Exception as e:  # noqa: BLE001
                self.__dict__.setdefault("_planned_err", {})[k] = "%s: %s" % (type(e).__name__, str(e)[:200])
                cache[k] = []
        return cache[k]

    def typical(self, runs, extra=None) -> dict:
        """(test, system) -> (seconds, source): the median duration of this campaign's finished units of the test,
        else of the tier-M units in the results mirror, else the plan's own duration parameter."""
        own = {}
        for r in runs.values():
            tests = {u: s["test"] for s in r.get("steps") or [] for u in s.get("units") or []}
            for u, x in (r.get("unit_status") or {}).items():
                a, b = cstatus._ts(x.get("started_at")), cstatus._ts(x.get("ended_at"))
                if x.get("status") == "done" and a and b and b > a and u in tests:
                    own.setdefault((tests[u], cstatus.unit_system(u)), []).append(b - a)
        for k, v in (extra or {}).items():
            own.setdefault(k, []).append(v)
        med = lambda v: sorted(v)[len(v) // 2]  # noqa: E731
        out = {k: (med(v), "measured in this campaign, %d unit(s)" % len(v)) for k, v in own.items()}
        for k, v in self.mirror_durations().items():
            out.setdefault(k, (med(v), "measured on tier M in earlier rounds, %d unit(s)" % len(v)))
        return out

    def add_schedules(self, camp, results):
        """Per job: `schedule` (every unit's start and end, actual or estimate, adding up to the job's ETA),
        `step_end` (the end of the step running now) and `schedule_check`. Recomputed from the files each cycle."""
        es = getattr(self, "_eta_state", None)
        if not es:
            return
        spec = es["spec"]
        sj = {j["id"]: j for j in spec.get("jobs", [])}
        runs = {}
        for s in (results.get("stacks") or {}).values():
            runs.update(s.get("runs") or {})
        now = es["now"]
        pp_spec = spec.get("post_plan") or {}
        extra, prepared = {}, []
        for j in camp.get("jobs") or []:
            jid, v, js = j["id"], es["views"].get(j["id"]), es["jss"].get(j["id"]) or {}
            t = (es["etas"].get(jid) or (None, None))[0]
            if not v or v["kind"] not in cstatus.POST_PLAN_KINDS or not t:
                continue
            s_j = sj.get(jid) or {}
            rno = int(s_j.get("round") or 1)
            post = js.get("post") or {}
            main_run = (js.get("main_conductor_run") if post.get("run") else None) or js.get("conductor_run")
            own_pp = s_j.get("post_plan", "inherit")
            pp_plan = own_pp if isinstance(own_pp, str) and own_pp != "inherit" else \
                (pp_spec.get("plan") if own_pp == "inherit" and v["kind"] in (pp_spec.get("kinds") or []) else None)
            steps, units, src = [], {}, {}
            for cr, role, plan in ((main_run, "main", s_j.get("plan")), (post.get("run"), "post", pp_plan)):
                if role == "post" and not v["post_plan_h"]:
                    continue
                r = runs.get(cr) if cr else None
                if r and r.get("steps"):
                    steps += [{"key": x.get("key"), "test": x.get("test"), "role": role, "units": x.get("units") or []}
                              for x in r["steps"]]
                    for u, x in (r.get("unit_status") or {}).items():
                        units[u] = {"started_at": x.get("started_at"), "ended_at": x.get("ended_at"),
                                    "status": x.get("status")}
                    # a running step the conductor has not archived yet has no recorded start (the dashboard shows
                    # its units from the time it first saw them): it started when the step before it ended
                    prev = None
                    for x in r["steps"]:
                        us_ = x.get("units") or []
                        for u in us_:
                            uu = units.get(u) or {}
                            if not x.get("started") and not uu.get("ended_at") and uu.get("started_at") and prev:
                                if cstatus._ts(uu["started_at"]) > prev + 120:
                                    uu.update(started_at=prev, start_kind="derived")
                        ends = [cstatus._ts((units.get(u) or {}).get("ended_at")) for u in us_]
                        ends = [e for e in ends if e]
                        if ends:
                            prev = max(ends + [prev or 0])
                    src[role] = "the run's steps"
                elif plan:
                    steps += self.planned_steps(plan, rno, role)
                    src[role] = "the plan (%s, round index %d)" % (plan, rno)
            sec, x = self.secondary(), js.get("_secondary") or {}
            if v.get("secondary_rule") or x.get("stage") in ("done", "failed"):
                # D-84: the secondary post-plan's steps (from its run, else the steps its job wrote), after the post
                r = runs.get(x.get("run")) if x.get("run") else None
                if r and r.get("steps"):
                    steps += [{"key": y.get("key"), "test": y.get("test"), "role": "post", "units": y.get("units") or []}
                              for y in r["steps"]]
                    for u, y in (r.get("unit_status") or {}).items():
                        units[u] = {"started_at": y.get("started_at"), "ended_at": y.get("ended_at"),
                                    "status": y.get("status")}
                    src["secondary"] = "the secondary run's steps"
                else:
                    steps += [{"key": y.get("key"), "test": y.get("test"), "role": "post",
                               "units": list(y.get("units") or [])}
                              for y in ((sec.get("steps") or {}).get(str(rno)) or [])]
                    src["secondary"] = "the secondary post-plan (%s)" % (sec.get("plan") or "-")
                for u, y in (x.get("units") or {}).items():
                    if isinstance(y, dict) and u not in units:
                        units[u] = {k: y.get(k) for k in ("started_at", "ended_at", "status")}
            # a rerun in progress (recovery): the unit runs again from its rerun's start; its earlier attempt's end no
            # longer ends it
            rvr = js.get("rerun") if isinstance(js.get("rerun"), dict) else js.get("_recovery")
            for y in (rvr or {}).get("units") or [] if isinstance(rvr, dict) else []:
                if isinstance(y, dict) and y.get("unit") and y.get("started_at"):
                    units[y["unit"]] = {"started_at": y.get("started_at"), "ended_at": y.get("ended_at"),
                                        "status": y.get("state") or y.get("status")}
            m = es["ms"].get(jid) or {}
            proj = {}
            if m.get("load_end"):
                for x in steps:
                    if x["test"] == "TC-ING-01" and x["role"] == "main":
                        for u in x["units"]:
                            if not cstatus._ts((units.get(u) or {}).get("ended_at")):
                                proj[u] = ((m["os_end"] if cstatus.unit_side(u) == "os" else m["load_end"]),
                                           "measured projection: " + str(m.get("load_basis") or m.get("basis")))
                                a = (units.get(u) or {}).get("started_at")
                                a = a if isinstance(a, (int, float)) else cstatus._ts(a)
                                if cstatus.unit_side(u) == "ch":
                                    a = m["os_end"]          # ClickHouse (either schema) loads after OpenSearch
                                if a and proj[u][0] > a:
                                    extra[("TC-ING-01", cstatus.unit_system(u))] = proj[u][0] - a
            prepared.append((j, v, js, t, steps, units, proj, src, s_j))
        for j, v, js, t, steps, units, proj, src, s_j in prepared:
            weights = self.typical(runs, extra)
            for plan in (s_j.get("plan"), (pp_spec or {}).get("plan")):
                for k, sec in self.plan_seconds(plan).items() if plan else []:
                    weights.setdefault(k, (sec, "plan parameter"))
            est, post_s = v["estimate_h"] * 3600, v["post_plan_h"] * 3600
            started = cstatus._ts(js.get("run_started"))
            ph = js.get("phase")
            start_t = started if started and ph in ("running", "trials", "archiving", "done", "halted",
                                                    "rerunning") else t - post_s - est
            rows, run_end = cstatus.round_schedule(steps, start_t, t - post_s, t, units, weights, now, proj)
            out = []
            for r in rows:
                # `system` is the Mission Control side the app draws (a ClickStack unit on the ClickHouse side);
                # `unit_system` keeps the unit's own suffix (os, ch, cs, both)
                out.append(dict(r, system=r["side"], unit_system=r["system"],
                                start=iso(r["start"]) if r["start"] else None,
                                end=iso(r["end"]) if r["end"] else None))
            j["schedule"] = out or None
            j["schedule_source"] = src or None
            cur = [r for r in rows if r["start_kind"] in ("actual", "derived") and r["end_kind"] == "estimate"]
            cn = (js.get("progress") or {}).get("counters") or {}
            prog = None
            if cn.get("rows_total"):
                prog = "loaded %s of %s rows (%.0f%%) at %s rows/s over the last 60 s" % (
                    cstatus._count(cn.get("rows_done") or 0), cstatus._count(cn["rows_total"]),
                    100.0 * (cn.get("rows_done") or 0) / cn["rows_total"], cstatus._count(cn.get("rows_per_s_60s") or 0))
            elif cn.get("requests_planned"):
                prog = "%s of %s requests" % (cn.get("requests_done"), cn["requests_planned"])
            elif cn.get("step"):
                prog = "open-loop step %s at %s req/s offered" % (cn["step"], cn.get("offered_rps"))
            for r in out:
                if prog and r["start_kind"] in ("actual", "derived") and r["end_kind"] == "estimate":
                    r["progress"] = prog
            j["step_end"] = {"at": iso(run_end), "kind": "estimate", "units": [r["unit"] for r in cur],
                             "progress": prog,
                             "basis": "; ".join(dict.fromkeys(r["basis"] for r in cur))[:400]} if run_end else None
            last = max((r["end"] for r in rows if r["end"]), default=None)
            j["schedule_check"] = {"last_end": iso(last) if last else None, "eta": iso(t),
                                   "adds_up": bool(last) and abs(last - t) < 1.0,
                                   "round_start": iso(start_t),
                                   "round_start_kind": "actual" if start_t == started else "estimate"}

    # ---------------------------------------------------------------- H-30 overlay (obench.rederive_d77)
    INPUT_DIRS = ("state", "www", "stacks")      # D-405: the campaign home's directories its documents are built from

    def input_fingerprint(self) -> tuple:
        """D-405: (digest, newest) of every local input this campaign's documents are built from. The files are
        those under the campaign home's state/, www/ and stacks/, the controller's stacks/ (an engine instance reads
        a leased stack's files there) and multi-campaign summaries (www/summaries), and the campaign's overlay files
        (recovery, post-plans, G-06 and H-30 verdicts), each by
        path, size and modification time; `newest` is the latest modification time among them. The digest also
        covers the registry entry's active flag and poll time, the registered campaign ids (they decide which
        campaign owns a merged report directory) and the truth check's verdict for the campaign (its problems with
        digits removed, not the time of the check). A running engine rewrites its status file on every poll, so a
        live campaign's digest changes every cycle."""
        h, newest = hashlib.sha256(), 0.0
        cid = str(self.entry.get("id") or "")

        def add(p):
            nonlocal newest
            try:
                s = os.stat(p)
            except OSError:
                h.update(("-%s\0" % p).encode())
                return
            h.update(("%s\0%d\0%d\0" % (p, s.st_size, s.st_mtime_ns)).encode())
            newest = max(newest, s.st_mtime)

        roots = [Path(self.home) / d for d in self.INPUT_DIRS] + [Path(self.root_home) / "www" / "summaries"]
        if Path(self.root_home) != Path(self.home):
            roots.append(Path(self.root_home) / "stacks")        # env_of: a leased stack's env.json and records
        for r in roots:
            for dp, dns, fns in os.walk(r):
                dns.sort()
                for f in sorted(fns):
                    add(os.path.join(dp, f))
        ov = Path(self.root_home) / "overlays"
        for p in (self.recovery_path(), self.secondary_path(), ov / "g06" / ("%s.json" % cid),
                  ov / "h30" / ("%s.json" % cid)):
            add(p)
        t = read_json(self.truth_path) if getattr(self, "truth_path", None) else None
        verdict = {k: (t or {}).get(k) for k in ("ok", "problems", "pending")} if isinstance(t, dict) else None
        h.update(re.sub(r"\d+", "#", json.dumps(verdict, sort_keys=True, default=str)).encode())
        h.update(json.dumps([self.entry.get("active"), self.entry.get("last_poll_at"),
                             list(self.campaign_ids)], default=str).encode())
        return h.hexdigest(), newest

    def overlay_path(self) -> Path:
        """The offline verdict overlay: overlays/g06/<campaign>.json (G-06 re-derivations, D-85/D-87/D-89, with the
        H-30 records carried over) when it exists, else overlays/h30/<campaign>.json."""
        cid = str(self.entry.get("id") or (read_json(self.state_path) or {}).get("campaign") or "")
        g = Path(self.root_home) / "overlays" / "g06" / ("%s.json" % cid)
        return g if g.exists() else Path(self.root_home) / "overlays" / "h30" / ("%s.json" % cid)

    def rederived(self, cr, unit) -> dict | None:
        """The re-derived D-77 verdict of one unit from the campaign's overlay file (written by the H-30 job from the
        results mirror, never by the engine), when it changed the engine's verdict; read again when the file
        changes."""
        p = self.overlay_path()
        try:
            mt = p.stat().st_mtime
        except OSError:
            self._ov = ({}, None)
            return None
        if getattr(self, "_ov", ({}, None))[1] != mt:
            idx = {}
            for r in ((read_json(p) or {}).get("units") or {}).values():
                if isinstance(r, dict) and r.get("changed"):
                    idx[(r.get("run"), r.get("unit"))] = {
                        "label_tag": r.get("tag") or "re-derived (H-30)", "rules": r.get("rules") or ["H-30"],
                        "g06": r.get("g06"), "engine_g06": r.get("engine_g06"),
                        "status": r.get("status"), "label": r.get("label"),
                        "d77": r.get("d77"), "engine_status": r.get("engine_status"),
                        "engine_label": r.get("engine_label"), "step_above": r.get("step_above"),
                        "step_above_p99_ms": r.get("step_above_p99_ms"),
                        "step_above_sample_p99_ms": r.get("step_above_sample_p99_ms"), "notes": r.get("notes"),
                        "built": (read_json(p) or {}).get("built")}
            self._ov = (idx, mt)
        return self._ov[0].get((cr, unit))

    def audit_doc(self):
        """The engine's append-only command audit log (www/audit.json, newest last), newest first, at most 200."""
        a = read_json(self.status_path.parent / "audit.json")
        rows = []
        for r in a if isinstance(a, list) else []:
            c = r.get("command") or {}
            if isinstance(c.get("raw"), str):            # rejected before parsing: the raw text, parsed if possible
                try:
                    c = dict(json.loads(c["raw"]), raw=True)
                except ValueError:
                    c = {"raw": True}
            rows.append({"applied_at": r.get("applied_at"), "result": r.get("result"), "reason": r.get("reason"),
                         "source": (r.get("source") or "").split(":")[0], "action": c.get("action"),
                         "target": c.get("target"), "params": c.get("params"), "nonce": c.get("nonce"),
                         "requested_at": c.get("requested_at"), "requested_by_ip": c.get("requested_by_ip")})
        return {"generated": iso(), "entries": list(reversed(rows))[:200]}

    def events_doc(self, st):
        """The newest 300 events. Each text has its sensitive values replaced in place (redact_event_text), so the
        rest of the line stays readable; the document still passes the denylist check before it is written."""
        evs = []
        for e in (st.get("events") or [])[-300:]:
            e = dict(e)
            if isinstance(e.get("text"), str):
                e["text"] = redact_event_text(e["text"])
            evs.append(e)
        return {"events": scrub(evs)}

    def repro_doc(self, st):
        recs = []
        for p in sorted(glob.glob(str(self.home / "stacks" / "*" / "record-*.json"))):
            r = read_json(p)
            if r:
                recs.append(scrub(r))
        return {"records": recs}

    # ---------------------------------------------------------------- host sampler series (S3 only)
    def host_names(self, run, acct, env):
        c = self.hosts.get(run)
        if c and time.time() - c[0] < HOSTS_EVERY_S:
            return c[1]
        s3 = self.session(acct).client("s3")
        pre = "runs/%s/hostmon/" % run
        r = s3.list_objects_v2(Bucket=env["bucket"], Prefix=pre, Delimiter="/")
        names = sorted(x["Prefix"][len(pre):].rstrip("/") for x in r.get("CommonPrefixes", []))
        self.hosts[run] = (time.time(), names)
        return names

    def poll_host(self, run, acct, env, name):
        s3 = self.session(acct).client("s3")
        pre = "runs/%s/hostmon/%s/%s-" % (run, name, name)
        k = (run, name)
        start = self.last_key.get(k) or "%s%d" % (pre, int(time.time() - 600))
        keys, tok = [], None
        while True:
            kw = {"Bucket": env["bucket"], "Prefix": pre, "StartAfter": start, "MaxKeys": 1000}
            if tok:
                kw = {"Bucket": env["bucket"], "Prefix": pre, "ContinuationToken": tok, "MaxKeys": 1000}
            r = s3.list_objects_v2(**kw)
            keys += [x["Key"] for x in r.get("Contents", [])]
            tok = r.get("NextContinuationToken")
            if not tok:
                break
        if not keys:
            return
        newest = sorted(keys)[-1]
        self.last_key[k] = newest
        body = s3.get_object(Bucket=env["bucket"], Key=newest)["Body"].read().decode()
        rows = [json.loads(x) for x in body.splitlines() if x.strip()]
        if not rows:
            return
        self.add_point(k, rows)

    def add_point(self, k, rows):
        def mean(f):
            v = [f(r) for r in rows]
            v = [x for x in v if x is not None]
            return round(sum(v) / len(v), 3) if v else None

        def sumkeys(r, pat):
            return sum(v for kk, v in r.items() if re.match(pat, kk) and isinstance(v, (int, float)))

        pt = {"t": int(rows[-1].get("t", time.time())),
              "cpu_pct": mean(lambda r: r.get("cpu_pct")),
              "iowait_pct": mean(lambda r: r.get("iowait_pct")),
              "mem_used_pct": mean(lambda r: (100.0 * (1 - r["mem_MemAvailable_kb"] / r["mem_MemTotal_kb"]))
                                   if r.get("mem_MemTotal_kb") else None),
              "disk_r_bps": mean(lambda r: sumkeys(r, r"disk_.*_r_bps$")),
              "disk_w_bps": mean(lambda r: sumkeys(r, r"disk_.*_w_bps$")),
              "net_rx_bps": mean(lambda r: sumkeys(r, r"net_.*_rx_bps$")),
              "net_tx_bps": mean(lambda r: sumkeys(r, r"net_.*_tx_bps$"))}
        s = self.series.setdefault(k, [])
        if s and s[-1]["t"] >= pt["t"]:
            return
        s.append(pt)
        cut = time.time() - KEEP_S
        while s and s[0]["t"] < cut:
            s.pop(0)

    # ---------------------------------------------------------------- OpenSearch domain service metrics
    METRICS = (("CPUUtilization", "Maximum"), ("JVMMemoryPressure", "Maximum"), ("SearchableDocuments", "Maximum"),
               ("IndexingRate", "Average"), ("FreeStorageSpace", "Minimum"), ("ThreadpoolWriteQueue", "Maximum"),
               ("ThreadpoolWriteRejected", "Maximum"))

    def poll_domain(self, run, acct, env):
        dom = (env.get("os") or {}).get("domain")
        acct_id = (self.bind.get("accounts", {}).get(acct) or {}).get("account_id")
        if not dom or not acct_id:
            return
        cw = self.session(acct).client("cloudwatch")
        have = self.domain.setdefault(run, {})
        end = time.time()
        last = max([v[-1][0] for v in have.values() if v] or [end - KEEP_S])
        start = max(end - KEEP_S, last - 300)
        q = [{"Id": "m%d" % i, "MetricStat": {"Metric": {"Namespace": "AWS/ES", "MetricName": m, "Dimensions": [
            {"Name": "DomainName", "Value": dom}, {"Name": "ClientId", "Value": str(acct_id)}]},
            "Period": 60, "Stat": stat}} for i, (m, stat) in enumerate(self.METRICS)]
        r = cw.get_metric_data(MetricDataQueries=q, StartTime=dt.datetime.fromtimestamp(start, dt.timezone.utc),
                               EndTime=dt.datetime.fromtimestamp(end, dt.timezone.utc), ScanBy="TimestampAscending")
        for res in r.get("MetricDataResults", []):
            m = self.METRICS[int(res["Id"][1:])][0]
            cur = {p[0]: p[1] for p in have.get(m, [])}
            for t, v in zip(res.get("Timestamps", []), res.get("Values", [])):
                cur[int(t.timestamp())] = round(v, 3)
            have[m] = sorted([t, v] for t, v in cur.items() if t >= end - KEEP_S)

    # ---------------------------------------------------------------- archived results (S3 only)
    def poll_results(self, run, acct, env, st):
        c = self.results.setdefault(run, {"at": 0, "units": {}, "etags": {}, "states": {}, "crun": {}, "runs": {}})
        if time.time() - c["at"] < RESULTS_EVERY_S:
            return
        c["at"] = time.time()
        s3 = self.session(acct).client("s3")
        bucket = env.get("data_bucket") or env["bucket"]
        pairs, runs = [], {}
        for jid, js in (st.get("jobs") or {}).items():
            for cr, label, extra in self.job_cruns(jid, js, self.bind):
                if (extra.get("stack_run") or js.get("run")) != run:
                    continue
                pairs.append((jid, cr))
                runs[cr] = dict(extra, job=jid, label=label)
        c["crun"] = {}
        for jid, cr in pairs:
            c["crun"].setdefault(jid, []).append(cr)
        c["runs"] = runs
        for jid, cr in pairs:
            pre = "runs/%s/conductor/%s/" % (run, cr)
            pg = s3.get_paginator("list_objects_v2")
            for page in pg.paginate(Bucket=bucket, Prefix=pre):
                for o in page.get("Contents", []):
                    key = o["Key"]
                    if key == pre + "events.jsonl":
                        if c["etags"].get(key) != o["ETag"]:
                            c["etags"][key] = o["ETag"]
                            body = s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode("utf-8", "replace")
                            evs = []
                            for ln in body.splitlines():
                                try:
                                    evs.append(json.loads(ln))
                                except ValueError:
                                    pass
                            c.setdefault("events", {})[cr] = evs
                        continue
                    if key == pre + "state.json":
                        if c["etags"].get(key) != o["ETag"]:
                            c["etags"][key] = o["ETag"]
                            try:
                                c["states"][cr] = json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
                            except ValueError:
                                pass
                        continue
                    parts = unit_parts(key)
                    if not parts or c["etags"].get(key) == o["ETag"]:
                        mm = re.search(r"/(r\d+-[A-Z][A-Z0-9-]*-(?:%s))/manifest\.json$" % cstatus.UNIT_SYSTEMS,
                                       key)
                        if mm and c["etags"].get(key) != o["ETag"]:
                            # the unit's attempt list: earlier attempts a rerun replaced, with the reason
                            c["etags"][key] = o["ETag"]
                            try:
                                man = json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
                                c.setdefault("replaced", {})[(cr, mm.group(1))] = [
                                    {"attempt": "a%s" % a.get("attempt"), "status": a.get("status"),
                                     "reason": str((a.get("superseded") or {}).get("reason") or "")[:300],
                                     "at": (a.get("superseded") or {}).get("at")}
                                    for a in man.get("attempts") or [] if isinstance(a, dict) and a.get("superseded")]
                            except (ValueError, AttributeError):
                                pass
                        continue
                    c["etags"][key] = o["ETag"]
                    try:
                        res = json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
                    except ValueError:
                        continue
                    rnd, test, system, attempt = unit_key_parts(key)
                    side = cstatus.system_side(system)
                    u = {"job": jid, "crun": cr, "round": rnd, "test": test, "side": side, "system": system,
                         "system_label": cstatus.SYSTEM_LABEL.get(system, system), "attempt": attempt,
                         "status": res.get("status"), "at": o["LastModified"].strftime("%Y-%m-%dT%H:%M:%SZ")}
                    if failure_text(res.get("error")):
                        u["error"] = str(res["error"])[:300]
                    idn = res.get("identity") if isinstance(res, dict) else None
                    if isinstance(idn, dict) and not all(idn.values()):
                        u["detail"] = "row identity failed on %s" % ", ".join(sorted(k for k, v in idn.items() if not v))
                        ur = res.get("row_check_unreadable") if isinstance(res.get("row_check_unreadable"), dict) else {}
                        if ur:                # D-178: the row check the target did not answer, as the client got it
                            u["detail"] += "; " + "; ".join("%s not readable: HTTP %s: %s" % (
                                t, (v or {}).get("http_status") or "none",
                                redact_text(" ".join(str((v or {}).get("error") or "").split()))[:200])
                                for t, v in sorted(ur.items()))
                    q = serial_summary(res)
                    if q:
                        u["queries"] = q
                    hl = unit_headline(test, res)
                    if hl:
                        u["headline"] = hl[:400]
                    rq = res.get("queries") if isinstance(res, dict) else None
                    if isinstance(rq, dict):
                        u["query_ids"] = sorted(rq)          # every query the unit's result has, timed or not
                    if test == "TC-VAL-01":
                        u["validation"] = {k: res.get(k) for k in ("counts", "excluded", "queries")}
                    if test == "TC-ING-01":
                        u["ingest"] = {k: res.get(k) for k in ("rows", "rows_per_s", "seconds", "identity",
                                                               "loader_setting", "status")}
                        u["ingest"]["targets"] = {t: {x: v.get(x) for x in ("rows", "rows_per_s", "seconds",
                                                                           "errors", "rejected", "conc",
                                                                           "with_retries")}
                                                  for t, v in (res.get("targets") or {}).items()}
                        wr = {t: v["with_retries"] for t, v in (res.get("targets") or {}).items()
                              if isinstance(v, dict) and v.get("with_retries")}
                        if wr:                       # D-176: the "with retries" flag beside the ingest figure
                            u["ingest"]["with_retries"] = wr
                            u["headline"] = ((u.get("headline") or "") + " [with retries: %s]" % "; ".join(
                                "%s %s items, %s bulks re-sent" % (t, f.get("items_resent_total", sum(
                                    (f.get("items_resent") or {}).values())), f.get("bulks_resent", 0))
                                for t, f in sorted(wr.items()))).strip()[:400]
                        ingest_merges(u, res)       # D-179: the failed merges, reported, in the unit's one line
                    c["units"][key] = u

    # ---------------------------------------------------------------- documents
    def loading_doc(self, st, stacks):
        out = {}
        for run, s in stacks.items():
            js = [st["jobs"][j] for j in s["jobs"]]
            cur = [(j, (st["jobs"][j].get("conductor") or {}).get("current")) for j in s["jobs"]]
            res = self.results.get(run) or {}
            ing = [u for u in (res.get("units") or {}).values() if u["test"] == "TC-ING-01"]
            clients = {h: self.series.get((run, h), []) for (r, h) in list(self.series) if r == run
                       and h.startswith("cli")}
            out[run] = {"down": s["down"], "jobs": s["jobs"], "current": cur,
                        "phases": {j: x.get("phase") for j, x in zip(s["jobs"], js)},
                        "rows_expected": (s["env"].get("load") or {}).get("rows") if isinstance(
                            s["env"].get("load"), dict) else None,
                        "os_docs": (self.domain.get(run) or {}).get("SearchableDocuments", []),
                        "os_indexing_rate": (self.domain.get(run) or {}).get("IndexingRate", []),
                        "os_write_queue": (self.domain.get(run) or {}).get("ThreadpoolWriteQueue", []),
                        "os_write_rejected": (self.domain.get(run) or {}).get("ThreadpoolWriteRejected", []),
                        "client_cpu": {h: [[p["t"], p["cpu_pct"]] for p in v] for h, v in clients.items()},
                        "client_net_tx": {h: [[p["t"], p["net_tx_bps"]] for p in v] for h, v in clients.items()},
                        "ch_disk_w": {h: [[p["t"], p["disk_w_bps"]] for p in v] for (r, h), v in self.series.items()
                                      if r == run and h.startswith("ch")},
                        "ingest_units": ing}
        return {"stacks": out}

    def resources_doc(self, stacks):
        out = {}
        for run, s in stacks.items():
            hosts = {h: v for (r, h), v in self.series.items() if r == run}
            out[run] = {"down": s["down"], "hosts": hosts, "domain": self.domain.get(run) or {},
                        "polled": run in getattr(self, "_active", set()),
                        "types": {"os": (s["env"].get("os") or {}).get("instance_type"),
                                  "os_count": (s["env"].get("os") or {}).get("count"),
                                  "ch": (s["env"].get("ch") or {}).get("instance_type"),
                                  "ch_count": (s["env"].get("ch") or {}).get("count"),
                                  "client": (s["env"].get("client_spec") or {}).get("instance_type")}}
        return {"stacks": out, "window_s": KEEP_S}

    def results_doc(self, st, status=None):
        stacks = {}
        for run, c in self.results.items():
            # a restarted job gets a new conductor run id: show only the units of each job's current conductor run
            cur = {cr for crs in (c.get("crun") or {}).values() for cr in crs}
            units = sorted((u for u in c["units"].values() if u.get("crun") in cur),
                           key=lambda u: (u["round"], u["test"], u["side"], u["attempt"]))
            runs = {}
            sjobs = {j["id"]: j for j in (status or {}).get("jobs", [])}
            now = time.time()
            for cr, meta in (c.get("runs") or {}).items():
                cst = (c.get("states") or {}).get(cr) or {}
                js = dict(sjobs.get(meta["job"]) or {}, **{"phase": (st["jobs"].get(meta["job"]) or {}).get("phase")})
                js.setdefault("observed_at", (status or {}).get("checked") or (status or {}).get("generated_at"))
                cond = cstatus.conductor_view(js, now, self.poll_s)
                if meta.get("current") is False:     # an earlier tune trial or partition: that run has ended
                    cond.update(alive=False, ended=True, reason=meta.get("state") or "the trial ended")
                jst = st["jobs"].get(meta["job"]) or {}
                post = jst.get("post") or {}
                rerun = self.post_tests(post) if post.get("run") else []
                csteps = cst.get("steps") or []
                if not csteps and meta.get("current") is not False and post.get("run") == cr:
                    # a running post-plan whose conductor has not archived its state yet: steps from its plan, units
                    # running or pending from the engine's live state (its current step)
                    csteps = self.post_plan_steps(jst, (c.get("states") or {}).get(jst.get("main_conductor_run")), rerun)
                plan_units = [u for x in csteps for u in (x.get("units") or [])]
                evs = list((c.get("events") or {}).get(cr) or [])
                # the engine's own per-unit records (contract 3.3, read from the conductor's unit_end events at each
                # poll) are newer than the archive: add them as events so the same rule decides
                eu = (sjobs.get(meta["job"]) or {}).get("units_status") or (sjobs.get(meta["job"]) or {}).get("unit_status")
                if isinstance(eu, dict):
                    eu = [dict(v, unit=k) for k, v in eu.items() if isinstance(v, dict)]
                last = {}                    # each unit's newest archived event
                for e in evs:
                    if e.get("unit") and e.get("kind") in ("unit_start", "unit_end"):
                        last[e["unit"]] = e
                for x in eu if isinstance(eu, list) and meta.get("current") is not False else []:
                    if x.get("conductor_run") not in (None, cr) or not x.get("unit"):
                        continue
                    a = last.get(x["unit"])
                    if a is not None and str(a.get("ts") or "") >= str(x.get("ended_at") or x.get("started_at") or ""):
                        continue             # the archive already has this unit as new as the engine's record
                    if x.get("started_at"):
                        evs.append({"kind": "unit_start", "unit": x["unit"], "ts": x["started_at"]})
                    if x.get("status") in cstatus.FINAL:
                        evs.append({"kind": "unit_end", "unit": x["unit"], "status": x["status"],
                                    "ts": x.get("ended_at"), "gates_failed": x.get("gates_failed")})
                # the engine's current step (its conductor's own `current`) is running now even before the conductor
                # archives a unit_start: its units start at the step's start, so the matrix never shows them pending
                ecur = ((st["jobs"].get(meta["job"]) or {}).get("conductor") or {}).get("current")
                started = {e.get("unit") for e in evs if e.get("kind") in ("unit_start", "unit_end")}
                for x in csteps if ecur and meta.get("current") is not False else []:
                    if x.get("key") == ecur:
                        for u in x.get("units") or []:
                            if u not in started:
                                evs.append({"kind": "unit_start", "unit": u, "ts": x.get("started") or
                                            js.get("observed_at")})
                ust = cstatus.unit_states(plan_units, evs, cond, now, self.poll_s)
                rerun_overlay(ust, jst, cr)          # Units being rerun now, from the engine's live state
                for k, v in ust.items():             # the Mission Control side (a ClickStack unit is on CH)
                    v.setdefault("side", cstatus.unit_side(k))
                    v.setdefault("system", cstatus.unit_system(k))
                arch = {"r%s-%s-%s" % (str(u["round"]).lstrip("r"), u["test"], u.get("system") or u["side"]): u
                        for u in c["units"].values() if u.get("crun") == cr}
                # the conductor's own per-unit error (state.json units_result), e.g. a hold with no knee to hold
                urs = {x["unit"]: x for y in csteps for x in (y.get("units_result") or [])
                       if isinstance(x, dict) and x.get("unit")}
                for k, v in ust.items():
                    if v.get("status") in ("failed", "invalid"):
                        a = dict(arch.get(k) or {})
                        if not failure_text(a.get("error")) and failure_text((urs.get(k) or {}).get("error")):
                            a["error"] = urs[k]["error"]
                        v["reason"] = cstatus.failure_reason(v["status"], a.get("error"), v.get("gates_failed"),
                                                             a.get("detail")) \
                            if (a.get("error") or a.get("detail") or not failure_text(v.get("reason"))) else v["reason"]
                short = None
                if meta.get("label") == "main plan" and post.get("run"):
                    # units the round's post-plan reruns (D-71, D-79, D-80) no longer count: superseded, not failed
                    short = "main"
                    dec = decision_of(post.get("plan"))
                    earlier = ["%s (%s, superseded by %s)" % (h.get("run"), decision_of(h.get("plan")) or "-",
                                                              h.get("superseded"))
                               for h in jst.get("post_history") or [] if isinstance(h, dict) and h.get("superseded")]
                    for k, v in ust.items():
                        m = re.match(r"^r\d+-(.+)-(%s)$" % cstatus.UNIT_SYSTEMS, k)
                        if m and m.group(1) in rerun:
                            v.update(was=v.get("status"), status="superseded",
                                     superseded_by={"conductor_run": post["run"], "decision": dec,
                                                    "plan": os.path.basename(str(post.get("plan") or "")),
                                                    "running": jst.get("phase") == "running",
                                                    "earlier": earlier or None},
                                     reason="superseded by the %s post-plan %s%s; this attempt %s%s" % (
                                         dec or "", post["run"], " (running)" if jst.get("phase") == "running" else "",
                                         v.get("status"), (": " + str(v["reason"])[:300]) if v.get("reason") and
                                         v.get("status") in ("failed", "invalid") else ""))
                elif post.get("run") == cr:
                    short = decision_of(post.get("plan")) or "post-plan"
                for k, v in ust.items():         # H-30: an offline re-derivation of a D-77 verdict (overlay file)
                    rd = self.rederived(cr, k)
                    if rd:
                        v["rederived"] = rd
                runs[cr] = dict(meta, conductor_state=cst.get("state"), halted=cst.get("halted"), conductor=cond,
                                unit_status=ust, short=short,
                                replaced={u: v for (r_, u), v in (c.get("replaced") or {}).items()
                                          if r_ == cr and v} or None,
                                steps_source="plan (the conductor has not archived its state yet)"
                                if csteps and csteps[0].get("from_plan") else None,
                                steps=[{k: x.get(k) for k in ("key", "test", "round", "status", "started", "ended",
                                                              "type", "phase", "units", "from_plan")}
                                       for x in csteps])
            jobs = {j: (st["jobs"].get(j) or {}).get("phase") for j in c.get("crun", {})}
            final = bool(jobs) and all(p == "done" for p in jobs.values())
            stacks[run] = {"jobs": jobs, "conductor_runs": c.get("crun"), "runs": runs, "units": units,
                           "interim": not final}
        sweeps = {}
        for p in sorted(glob.glob(str(self.home / "stacks" / "*" / "sweep" / "sweep-*.json"))):
            d = read_json(p)
            if d:
                name = Path(p).stem
                sweeps[name] = {"system": d.get("system"), "rule": d.get("rule"), "grid": d.get("grid"),
                                "steps": [{k: s.get(k) for k in ("step", "conc", "bulk_mb", "rule_ok", "rows_per_s",
                                                                  "mb_per_s", "errors", "throttled_429",
                                                                  "client_cpu_max_avg_pct", "latency_p50_s",
                                                                  "latency_p99_s", "note")}
                                          for s in d.get("steps", [])], "best": d.get("best"),
                                "setting": d.get("setting")}
        tuning = []
        for pat in ("tune*.json", "selection*.json", "tuning*.json"):
            for p in sorted(glob.glob(str(self.home / "state" / pat))):
                d = read_json(p)
                if d is not None and len(json.dumps(d)) < 200000:
                    tuning.append({"file": Path(p).name, "record": scrub(d)})
        return {"stacks": stacks, "sweeps": sweeps, "frozen": st.get("frozen", {}), "tuning": tuning}

    # ---------------------------------------------------------------- failures (failures.json)
    def failure_runs(self, jid, js) -> list:
        """Every conductor run of a job that can hold a failed attempt, newest last: earlier attempts the engine
        aborted (restart), superseded post-plans, the main plan of a round in its post-plan, and the current run(s).
        Each: {cr, label, kind, stack_run, uri, superseded_by, rerun_tests}."""
        run = js.get("run")
        out = []
        cur = self.job_cruns(jid, js, self.bind)
        main_cr = js.get("main_conductor_run") or (cur[0][0] if cur else None)
        ab = [a for a in js.get("aborted") or [] if isinstance(a, dict) and a.get("conductor_run")]
        for i, a in enumerate(ab):
            nxt = ab[i + 1]["conductor_run"] if i + 1 < len(ab) else main_cr
            out.append({"cr": a["conductor_run"], "label": "attempt %s (aborted)" % a.get("n", i + 1), "kind": "aborted",
                        "stack_run": run, "uri": a.get("archive"), "ended": a.get("ended"),
                        "superseded_by": {"conductor_run": nxt, "decision": a.get("signal") or "restart",
                                          "label": "restarted: %s" % redact_text(a.get("reason") or "-")[:300]}})
        post = js.get("post") or {}
        hist = [p for p in js.get("post_history") or [] if isinstance(p, dict) and p.get("run")]
        for i, p in enumerate(hist):
            if not p.get("superseded"):
                continue
            nxt = hist[i + 1]["run"] if i + 1 < len(hist) else post.get("run")
            out.append({"cr": p["run"], "label": "post-plan %s" % os.path.basename(str(p.get("plan") or "")),
                        "kind": "post_superseded", "stack_run": run, "ended": p.get("ended"), "state": p.get("state"),
                        "superseded_by": {"conductor_run": nxt, "decision": p.get("superseded"),
                                          "label": "superseded (%s)" % p.get("superseded")}})
        rerun = set(self.plan_view({"plan": post.get("plan")}).get("plan_tests") or []) if post.get("plan") else set()
        for cr, label, extra in cur:
            r = {"cr": cr, "label": label or "current run", "kind": "current", "stack_run": extra.get("stack_run") or run,
                 "superseded_by": None}
            if label == "main plan" and post.get("run"):
                r.update(kind="main", rerun_tests=sorted(rerun) or None,
                         superseded_by={"conductor_run": post["run"], "decision": decision_of(post.get("plan")),
                                        "label": "rerun by post-plan %s" % os.path.basename(str(post.get("plan") or "")),
                                        "running": js.get("phase") == "running"})
            out.append(r)
        return out

    def _fold(self, s3, bucket, prefix, every):
        """state.json and events.jsonl of an archived conductor folder, cached (re-read after `every` seconds)."""
        k = (bucket, prefix)
        c = self._fails.setdefault("folders", {}).get(k)
        if c and time.time() - c["at"] < every:
            return c
        c = {"at": time.time(), "state": None, "events": []}
        try:
            c["state"] = json.loads(s3.get_object(Bucket=bucket, Key=prefix + "state.json")["Body"].read())
        except Exception:  # noqa: BLE001  a folder without a state file (not archived yet) has no record
            pass
        try:
            body = s3.get_object(Bucket=bucket, Key=prefix + "events.jsonl")["Body"].read().decode("utf-8", "replace")
            for ln in body.splitlines():
                try:
                    c["events"].append(json.loads(ln))
                except ValueError:
                    pass
        except Exception:  # noqa: BLE001
            pass
        self._fails["folders"][k] = c
        return c

    def _unit_detail(self, s3, bucket, adir, every):
        """result.json, gates.json, manifest.json and the logs of one unit attempt folder (top level only)."""
        k = (bucket, adir)
        c = self._fails.setdefault("units", {}).get(k)
        if c and time.time() - c["at"] < every:
            return c
        objs = {}
        try:
            for o in s3.list_objects_v2(Bucket=bucket, Prefix=adir, Delimiter="/").get("Contents", []):
                objs[o["Key"][len(adir):]] = o
        except Exception:  # noqa: BLE001
            objs = {}
        if c and c.get("etags") == {n: o.get("ETag") for n, o in objs.items()}:
            c["at"] = time.time()
            return c
        c = {"at": time.time(), "etags": {n: o.get("ETag") for n, o in objs.items()}, "files": sorted(objs)}

        def get(name, as_json=True, cap=262144):
            o = objs.get(name)
            if not o or (o.get("Size") or 0) > cap:
                return None
            try:
                b = s3.get_object(Bucket=bucket, Key=adir + name)["Body"].read()
                return json.loads(b) if as_json else b.decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                return None
        c["result"], c["gates"], c["manifest"] = get("result.json"), get("gates.json"), get("manifest.json")
        c["load_errors"] = get("load-errors.json")          # D-176: the load errors of an ingest unit
        logs = []
        for n in sorted(objs):
            if n.endswith(".log"):
                t = get(n, as_json=False)
                if t:
                    logs += ["[%s] %s" % (n, x) for x in log_tail(t)]
        c["log"] = logs
        self._fails["units"][k] = c
        return c

    def failure_records(self, st, results, stacks) -> tuple:
        """(records, runs): a record per attempt not `done`; per run its kind, what superseded it and, for runs
        that are not current, every unit's status (the dashboard's attempts table shows those next to the
        current attempt)."""
        recs, runs = [], []
        for jid, js in (st.get("jobs") or {}).items():
            if js.get("kind") not in self.UNIT_KINDS:
                continue
            for fr in self.failure_runs(jid, js):
                s = stacks.get(fr["stack_run"]) or {}
                env = s.get("env") or self.env_of(fr["stack_run"]) or {}
                if fr.get("uri"):
                    bucket, _, prefix = str(fr["uri"])[5:].partition("/")
                else:
                    bucket = env.get("data_bucket") or env.get("bucket")
                    prefix = "runs/%s/conductor/%s/" % (fr["stack_run"], fr["cr"])
                if not bucket:
                    continue
                prefix = prefix if prefix.endswith("/") else prefix + "/"
                acct = s.get("account") or self.account_of_bucket(bucket) or js.get("account")
                live = fr["kind"] == "current"
                every = RESULTS_EVERY_S if live else SUPERSEDED_EVERY_S
                pub = ((results.get("stacks") or {}).get(fr["stack_run"]) or {}).get("runs", {}).get(fr["cr"])
                cache = self.results.get(fr["stack_run"]) or {}
                s3 = None
                if pub is not None:          # the shared status rule already decided these (results.json)
                    # a unit the post-plan reruns is published `superseded` with its own status in `was`
                    ust = {k: dict(v, status=v.get("was") or v.get("status")) for k, v in
                           (pub.get("unit_status") or {}).items()}
                    arch = unit_status_from_archive((cache.get("states") or {}).get(fr["cr"]),
                                                    (cache.get("events") or {}).get(fr["cr"]))
                    for k, v in ust.items():
                        a = arch.get(k) or {}
                        for x in ("error", "saturation_failed", "attempt", "step", "type", "result_status"):
                            if a.get(x) is not None:
                                v.setdefault(x, a[x])
                else:
                    s3 = self.session(acct).client("s3")
                    f = self._fold(s3, bucket, prefix, every)
                    ust = unit_status_from_archive(f["state"], f["events"])
                runs.append({"job": jid, "conductor_run": fr["cr"], "label": fr["label"], "kind": fr["kind"],
                             "stack_run": fr["stack_run"], "superseded_by": fr.get("superseded_by"),
                             "rerun_tests": fr.get("rerun_tests"), "ended": fr.get("ended"),
                             "units": {k: {"status": v.get("status"), "started": v.get("started_at"),
                                           "ended": v.get("ended_at"), "attempt": v.get("attempt")}
                                       for k, v in sorted(ust.items())} if fr["kind"] != "current" else None})
                for unit, v in sorted(ust.items()):
                    if v.get("status") not in FAIL_STATUSES:
                        continue
                    if v.get("status") in ("stopped", "unknown") and not v.get("started_at"):
                        continue             # never started: not an attempt (the matrix shows it stopped)
                    m = re.match(r"^(r\d+)-(.+)-(%s)$" % cstatus.UNIT_SYSTEMS, unit)
                    rnd, test, system = m.groups() if m else (None, unit, None)
                    side = cstatus.system_side(system) if system else None
                    attempt = v.get("attempt") or "a1"
                    s3 = s3 or self.session(acct).client("s3")
                    d = self._unit_detail(s3, bucket, "%s%s/%s/" % (prefix, unit, attempt),
                                          every if v.get("status") != "unknown" else RESULTS_EVERY_S)
                    res = d.get("result") if isinstance(d.get("result"), dict) else {}
                    err = failure_text(v.get("error")) or failure_text(res.get("error")) or (
                        failure_text(v.get("reason")) if v.get("status") in ("stopped", "unknown") else None)
                    gates = bad_gates(d.get("gates"), d.get("manifest"), res)
                    sw = sweep_view(res, d.get("gates"), d.get("manifest"), v.get("error")) \
                        if (v.get("type") in SWEEP_TYPES or re.match(r"TC-(CON|HOLD|PEAK)-", test)) else None
                    tb = log_tail(res.get("traceback"), 20) if res.get("traceback") else []
                    sup = fr.get("superseded_by")
                    hl = Publisher.history_label(js, {"held_since": (js.get("held") or {}).get("since")
                                                       if isinstance(js.get("held"), dict) else None})
                    if hl and not sup:       # a held job whose run had halted is History, not a current failure
                        sup = {"conductor_run": None, "decision": "history",
                               "label": "History: %s %s (%s)" % (hl["label"], hl.get("at") or "", hl.get("why") or "")}
                    if fr["kind"] == "main" and fr.get("rerun_tests") is not None and test not in fr["rerun_tests"]:
                        sup = None           # the post-plan does not rerun this test: the main plan's attempt counts
                    rec = {"job": jid, "stack": js.get("stack"), "stack_run": fr["stack_run"], "conductor_run": fr["cr"],
                           "run_label": fr["label"], "run_kind": fr["kind"], "unit": unit, "round": rnd, "test": test,
                           "side": side, "system": system,
                           "system_label": cstatus.SYSTEM_LABEL.get(system, system) if system else None,
                           "attempt": attempt, "status": v.get("status"),
                           "started": v.get("started_at"), "ended": v.get("ended_at") or (
                               fr.get("ended") if v.get("status") == "stopped" else None),
                           "counts": sup is None, "superseded_by": sup,
                           "error": redact_text(err)[:ERROR_CAP] if err else None, "error_class": error_class(err),
                           "gates_failed": gates, "gate_ids": v.get("gates_failed") or None, "sweep": sw,
                           "log_tail": (tb + (d.get("log") or []))[-LOG_LINES:] or None,
                           "evidence": "runs/%s/conductor/%s/%s/%s/" % (fr["stack_run"], fr["cr"], unit, attempt)
                           if not fr.get("uri") else "%s%s/%s/" % (prefix, unit, attempt),
                           "files": [x for x in d.get("files") or [] if x.endswith((".json", ".log"))][:20] or None,
                           "step": v.get("step")}
                    if (sw or {}).get("verdict") and not err and not gates:
                        rec["error_class"] = error_class(sw["verdict"])
                    d77 = (res.get("d77") or {}).get("reasons") if isinstance(res.get("d77"), dict) else None
                    if d77 or (v.get("saturation_failed") and (sw or {}).get("verdict")):
                        rec["d77"] = d77 or [sw["verdict"]]
                        rec["error_class"] = "D-77 not saturated"
                    warns = [g for g in gates if str(g.get("status")).lower() == "warn"]
                    if warns:
                        rec["warnings"] = warns
                    rec["cause"] = short_cause(v.get("status"), err, gates, sw, rec.get("d77"))
                    le = d.get("load_errors") if isinstance(d.get("load_errors"), dict) else {}
                    if isinstance(le.get("load_stop"), dict) and le["load_stop"].get("text"):
                        # D-195: what stopped the load, from its own records, instead of the first error line
                        rec["cause"] = "%s: %s" % (v.get("status"), redact_text(str(le["load_stop"]["text"]))[:400])
                    if le.get("mc_line"):           # D-176: the load's error counts in the same line
                        rec["cause"] += "; " + redact_text(str(le["mc_line"]))[:400]
                    if isinstance(res.get("merge_failures"), dict) and res["merge_failures"]:
                        # D-179: the failed merges, reported, in the same line
                        rec["cause"] += "; " + redact_text(mergefail.mc_line(res["merge_failures"]))[:400]
                    rd = self.rederived(fr["cr"], unit)
                    if rd:
                        rec["rederived"] = rd
                        rec["cause"] += "; %s: %s%s" % (rd.get("label_tag") or "re-derived (H-30)", rd.get("status"),
                                                          " (%s)" % rd["label"] if rd.get("label") else "")
                    recs.append({k: x for k, x in rec.items() if x is not None})
        return recs, runs

    def failures_doc(self, st, results, stacks) -> dict:
        recs, runs = self.failure_records(st, results, stacks)
        cur = [r for r in recs if r.get("counts")]
        sup = [r for r in recs if not r.get("counts")]
        cur.sort(key=lambda r: str(r.get("ended") or r.get("started") or ""), reverse=True)
        sup.sort(key=lambda r: str(r.get("ended") or r.get("started") or ""), reverse=True)
        doc = {"schema": "obench-mc-failures/1", "records": cur + sup, "runs": runs,
               "counts": {"current": len(cur), "superseded": len(sup)}}
        size = len(json.dumps(doc, default=str))
        if size > FAILURES_CAP:
            for r in reversed(doc["records"]):
                if size <= FAILURES_CAP:
                    break
                n = len(json.dumps(r.get("log_tail") or [], default=str))
                if r.pop("log_tail", None) is not None:
                    r["log_tail_dropped"] = True
                    size -= n
            while size > FAILURES_CAP and len(doc["records"]) > 1:
                size -= len(json.dumps(doc["records"].pop(), default=str))
                doc["truncated"] = True
        return doc

    # ---------------------------------------------------------------- output
    def on_disk_ok(self, name) -> bool:
        """The output file exists, is not empty and is the body last written (its hash equals the cached one)."""
        f = self.out / (name + ".json")
        try:
            b = f.read_bytes()
        except OSError:
            return False
        return bool(b) and hashlib.sha256(b).hexdigest() == self._hash.get(name)

    def write_atomic(self, name, body: str, ext: str = "json"):
        """Temp file in the same directory, fsync, rename: a failed write (e.g. a full disk) leaves the old file."""
        f = self.out / ("%s.%s" % (name, ext))
        tmp = f.with_name(".%s.tmp" % f.name)
        try:
            with open(tmp, "w") as fh:
                fh.write(body)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, f)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise

    def put(self, name, doc):
        raw = json.dumps(doc, default=str, separators=(",", ":"), sort_keys=True)
        rh = hashlib.sha256(raw.encode()).hexdigest()
        if self._hash.get("raw:" + name) == rh and self.on_disk_ok(name) and name not in self._unsent:
            return False                  # nothing changed since the last write: no redaction pass, no upload
        doc = deny_scrub(json.loads(raw))
        body = json.dumps(doc, default=str, separators=(",", ":"), sort_keys=True)
        hits = denied(body)
        if hits:
            raise ValueError("refusing to publish %s: denylist match %s" % (name, hits))
        h = hashlib.sha256(body.encode()).hexdigest()
        # the caches are set only after the file and the upload succeeded, so a failed write is retried next cycle
        self._hash.pop("raw:" + name, None)
        disk_ok = self.on_disk_ok(name)
        if not (self._hash.get(name) == h and disk_ok):
            self._hash.pop(name, None)
            self.write_atomic(name, body)
        # a file that was missing, empty or different on disk is uploaded again too
        same = self._hash.get(name) == h and disk_ok and name not in self._unsent
        self._hash[name] = h
        if same:
            self._hash["raw:" + name] = rh
            return False
        self._unsent.add(name)
        if self.bucket:
            self.home_s3().put_object(Bucket=self.bucket, Key="%s%s.json" % (self.prefix, name), Body=body.encode(),
                                      ContentType="application/json", CacheControl="no-store",
                                      ServerSideEncryption="AES256")
        self._unsent.discard(name)
        self._hash["raw:" + name] = rh
        return True

    def missing_units(self, camp, results):
        """Jobs that run units (rounds, quick runs, the rehearsal, tuning), are running or done, and for which no
        source gave the dashboard a single unit."""
        have = {}
        for s in (results.get("stacks") or {}).values():
            for meta in (s.get("runs") or {}).values():
                have[meta.get("job")] = have.get(meta.get("job"), 0) + len(meta.get("unit_status") or {})
        out = []
        for j in camp.get("jobs") or []:
            if j.get("kind") not in self.UNIT_KINDS or j.get("phase") not in ("running", "trials", "done"):
                continue
            ls = [v.get("state") for v in (j.get("stack_states") or {}).values()]
            if j.get("kind") == "quick" and not (j.get("parts") or []) and ls and \
                    all(x in ("undeployed", "deploying", "new", "preparing") for x in ls):
                continue                  # its own stacks are still being deployed or prepared: no group has started
            starts = [_age_s(p.get("started")) for p in j.get("parts") or []]
            if j.get("kind") == "quick" and starts and all(a is not None and a < NEW_GROUP_GRACE_S for a in starts):
                continue                  # every group started in the last 180 s: its first unit is not published yet
            n = have.get(j["id"], 0) + sum(p.get("units_total") or 0 for p in j.get("parts") or [])
            a = _age_s(j.get("run_started"))
            if not n and j.get("phase") == "running" and a is not None and a < NEW_RUN_GRACE_S:
                continue                  # a round started in the last two results polls: no unit archived yet
            if not n:
                out.append(j["id"])
        return out

    @staticmethod
    def failed_current(camp, results) -> int:
        """Failed or invalid units of the current attempts only: jobs under History / superseded do not count, nor a
        unit whose D-77 verdict an offline re-derivation (H-30) changed to a pass."""
        hist = {j["id"] for j in camp.get("jobs") or [] if j.get("history_label")}

        def bad(v):
            st = ((v.get("rederived") or {}).get("status")) or v.get("status")
            return st in ("failed", "invalid")
        n = 0
        for s in (results.get("stacks") or {}).values():
            for meta in (s.get("runs") or {}).values():
                if meta.get("job") in hist or meta.get("current") is False:
                    continue
                n += sum(1 for v in (meta.get("unit_status") or {}).values() if bad(v))
        for j in camp.get("jobs") or []:
            if j["id"] not in hist:
                n += sum(1 for p in j.get("parts") or [] for v in (p.get("unit_status") or {}).values()
                         if v.get("status") in ("failed", "invalid"))
        return n

    LIVE_PHASES = ("deploying", "preflight", "preparing", "running", "trials", "recovering", "rerunning", "reporting",
                   "archiving", "aborting", "tearing_down")

    def active_runs(self, st, status):
        """Stacks where work runs now: a job in a live phase (its own stack, or the stacks of its parts that have
        not ended), or a halted job whose units are being rerun. Host and domain series are published only for
        these."""
        act = set()
        for jid, js in (st.get("jobs") or {}).items():
            rec = js.get("_recovery") if isinstance(js.get("_recovery"), dict) else None
            rerun_live = rec and any(isinstance(u, dict) and u.get("state") == "running" for u in rec.get("units") or [])
            if js.get("phase") not in self.LIVE_PHASES and not rerun_live:
                continue
            cr = self.job_cruns(jid, js, self.bind)
            parts = [x for x in cr if x[2].get("stack_run")]
            if parts:
                act.update(x[2]["stack_run"] for x in parts if x[2].get("current"))
            elif js.get("run"):
                act.add(js["run"])
        return act

    def cycle(self):
        t0 = time.time()
        st, status = self.engine_files()
        stacks = self.stacks_in_use(st, status)
        errors = []
        active = self._active = self.active_runs(st, status)
        for run, s in stacks.items():
            if s["down"]:
                continue
            work = []
            if run in active:             # host and domain series only while a unit runs there
                work += [("hosts", lambda: [self.poll_host(run, s["account"], s["env"], h)
                                            for h in self.host_names(run, s["account"], s["env"])]),
                         ("domain", lambda: self.poll_domain(run, s["account"], s["env"]))]
            c = self.results.get(run) or {}
            known = {cr for crs in (c.get("crun") or {}).values() for cr in crs}
            now_crs = {x[0] for jid in s["jobs"] for x in self.job_cruns(jid, st["jobs"][jid], self.bind)
                       if (x[2].get("stack_run") or st["jobs"][jid].get("run")) == run}
            if c and now_crs - known:
                c["at"] = 0               # a new conductor run on this stack: read its archive now, not in 5 min
            if run in active or time.time() - c.get("at", 0) > 6 * RESULTS_EVERY_S:
                work.append(("results", lambda: self.poll_results(run, s["account"], s["env"], st)))
            for what, fn in work:
                try:
                    fn()
                except Exception as e:  # noqa: BLE001  one stack's read error never stops the others
                    errors.append("%s %s: %s: %s" % (run, what, type(e).__name__, str(e)[:200]))
        for run, s in stacks.items():
            if s["down"] and run not in self.results:
                try:
                    self.poll_results(run, s["account"], s["env"], st)
                except Exception as e:  # noqa: BLE001
                    errors.append("%s results: %s" % (run, type(e).__name__))
        camp = self.campaign_doc(st, status)
        results = self.results_doc(st, status)
        # every job that ran units must show them: a job that is running or done with no unit data anywhere is a
        # visible warning (and a truth-check mismatch), never an empty matrix
        camp["no_unit_data"] = self.missing_units(camp, results)
        camp["failed_current"] = self.failed_current(camp, results)
        try:
            self.add_schedules(camp, results)
        except Exception as e:  # noqa: BLE001  the per-test times never stop the other documents
            errors.append("schedule: %s: %s" % (type(e).__name__, str(e)[:200]))
        try:
            fails = self.failures_doc(st, results, stacks)
        except Exception as e:  # noqa: BLE001  the failure detail never stops the other documents
            fails = None
            errors.append("failures: %s: %s" % (type(e).__name__, str(e)[:200]))
        errors += self.publish_reports(camp)
        errors += self.publish_merged_reports(camp, st)
        errors += self.publish_summaries(camp)       # D-366
        errors += self.publish_full_reports(camp, st, status)
        camp["publisher"] = {"generated": iso(), "cycle_s": round(time.time() - t0, 2), "errors": errors[-20:],
                             "stale_inputs": dict(getattr(self, "stale_inputs", {}) or {}) or None}
        docs = [("campaign", camp)]
        # hourly, and at once when the published file is missing, empty or not what was last written (a write that
        # failed, e.g. on a full disk) or its last build or upload failed
        if time.time() - self._explain_at > 3600 or not self.on_disk_ok("explain") or "explain" in self._unsent:
            try:
                ex = self.explain_doc(self.spec(camp.get("campaign")))
                docs.append(("explain", ex))
                self._explain_missing = ex.get("missing") or []
                self._explain_at = time.time()
            except Exception as e:  # noqa: BLE001  retried next cycle (the time stays unset)
                self._explain_at = 0.0
                errors.append("explain: %s: %s" % (type(e).__name__, str(e)[:200]))
        camp["explain_missing"] = getattr(self, "_explain_missing", None) or None
        camp["explain_state"] = getattr(self, "_explain_state", None)
        changed = []
        for n, d in docs + [("events", self.events_doc(st)), ("audit", self.audit_doc()),
                            ("loading", self.loading_doc(st, stacks)),
                            ("resources", self.resources_doc(stacks)), ("results", results),
                            ("repro", self.repro_doc(st))] + ([("failures", fails)] if fails else []):
            try:
                if self.put(n, d):
                    changed.append(n)
            except ValueError as e:
                errors.append(str(e))
            except Exception as e:  # noqa: BLE001  e.g. ENOSPC: the old file stays, the next cycle retries
                if n == "explain":
                    self._explain_at = 0.0
                errors.append("%s: %s: %s" % (n, type(e).__name__, str(e)[:200]))
        # whether the explanations are published (on disk, not empty, uploaded): the truth check reads this next cycle
        ok = self.on_disk_ok("explain") and "explain" not in self._unsent
        self._explain_state = {"ok": ok, "why": None if ok else (
            "not uploaded" if "explain" in self._unsent else "empty or missing on the controller")}
        return {"changed": changed, "errors": errors, "seconds": round(time.time() - t0, 2)}


BUILDER_FRESH_S = 300


def builder_key(deployment) -> str:
    """D-407: the key of the controller's combined-summary builder (obench.report.combined.builder): no campaign key
    has this form, since a campaign id starts with a letter or digit."""
    return "%s--build" % (deployment or "local")


def read_registry(primary_bindings: str) -> dict:
    """Campaigns and stack leases. The registry (campaigns.json in the controller's campaign home) is a list of
    entries {id, home, status_path, state_path, engine_unit, started_at, last_poll_at, active}, or an object with
    `campaigns` and `leases` ([{stack, leased_to, since}]). Without a registry: the one campaign of the bindings."""
    b = yaml.safe_load(open(primary_bindings))
    reg = read_json(Path(b["home"]) / "campaigns.json")
    if isinstance(reg, list):
        camps, leases = reg, []
    elif isinstance(reg, dict):
        camps, leases = reg.get("campaigns") or [], reg.get("leases") or []
    else:
        camps, leases = [], []
    if not camps:
        st = read_json(Path(b["home"]) / "state" / "campaign-state.json") or {}
        camps = [{"id": st.get("campaign") or b.get("campaign_id") or "campaign", "home": b["home"], "active": True,
                  "source": "bindings (no registry yet)"}]
    out = []
    for c in camps:
        if c.get("id") and re.match(r"^[a-z0-9][a-z0-9-]{0,39}$", str(c["id"])):
            out.append(c)
    return {"campaigns": out, "leases": leases, "registry": reg is not None}


# Hub mode (D-109): one Mission Control stack per account that every deployment's publisher feeds.
# A hub deployment id has letters and digits only (no '-'): campaign ids do contain '-' (p1-os39-np2), so the key
# <deployment>-<campaign> is unambiguous only when the deployment is everything before its first '-'.
DEPLOYMENT = re.compile(r"^[a-z0-9]{2,21}$")
KEY = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")             # the API's campaign segment (api/<key>/..., reports/<key>/...)
INDEX_PREFIX = "data/index/"                               # one index file per deployment: data/index/<deployment>.json
HALTED = ("halted", "rejected", "failed_deploy", "teardown_unverified")


def campaign_key(deployment: str, cid: str) -> str:
    """A campaign's key in the hub, unique in the account: <deployment>-<campaign id>. The deployment id has no '-'
    (DEPLOYMENT), so the deployment is everything before the key's first '-'; with a '-' in both, two pairs could
    give one key (prod + p1-os39-np2 and prod-p1 + os39-np2). A key longer than 40 characters keeps its first 33 and gets
    6 hex digits of the whole one's SHA-256, so it stays valid for the API's campaign segment and still starts with
    <deployment>-."""
    if not DEPLOYMENT.match(str(deployment)):
        raise ValueError("bad hub deployment id %r: 2 to 21 of a-z 0-9, no '-' (the key <deployment>-<campaign> "
                         "must split at its first '-')" % (deployment,))
    k = "%s-%s" % (deployment, cid)
    if len(k) > 40:
        k = k[:33].rstrip("-") + "-" + hashlib.sha256(k.encode()).hexdigest()[:6]
    if not KEY.match(k):
        raise ValueError("not a valid campaign key: %r" % k)
    return k


def campaign_end(state_path) -> str | None:
    """When a campaign finished: the latest `ended` of the jobs in the engine's own state file, or None when no job
    has ended (or the file cannot be read). The final publish of a deployment shows it as the campaign's end time,
    not the time of that publish, which can be much later (a backfill of past runs)."""
    st = read_json(state_path) or {}
    jobs = st.get("jobs") if isinstance(st, dict) else None
    ends = [str(j["ended"]) for j in (jobs or {}).values() if isinstance(j, dict) and j.get("ended")]
    return max(ends) if ends else None


def campaign_state(jobs, active=True, final=False) -> str:
    """The status of a campaign in the index: ended (its deployment was torn down; the documents are frozen), running
    (a job in a live phase, or an active engine with work left), done (every job done), halted (a job halted, or an
    engine that stopped with work left)."""
    if final:
        return "ended"
    ph = [str((j or {}).get("phase") or "") for j in jobs or []]
    if any(x in Publisher.LIVE_PHASES for x in ph):
        return "running"
    if ph and all(x == "done" for x in ph):
        return "done"
    if any(x in HALTED for x in ph):
        return "halted"
    if active:
        return "running"
    return "done" if not ph else "halted"


def _s3_json(s3, bucket, key):
    """An S3 JSON object, or None when it does not exist."""
    try:
        return json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
    except Exception as e:  # noqa: BLE001
        if "NoSuchKey" in type(e).__name__ or "NoSuchKey" in str(e) or "Not Found" in str(e):
            return None
        raise


class MultiPublisher:
    """One Publisher per registered campaign, each writing data/<campaign>/<doc>.json, plus data/campaigns.json:
    the campaign list (the default is the most recently active one) and the stack leases.

    Hub mode (`deployment` set, D-109): every campaign is published under its key <deployment>-<campaign>
    (data/<key>/...), the campaign list goes to this deployment's own index file data/index/<deployment>.json (the
    hub's index function merges every deployment's file), and this publisher writes nothing else in the bucket. A
    key that another deployment's index already lists is not published (refused, reported in the cycle's errors).
    `final` is the last publish of a deployment that is torn down: every campaign is marked ended and its run
    controls are closed; the documents stay in the hub, frozen. data/<key>/controls.json exists while the campaign's
    engine reads its commands from commands/<key>/ in this bucket (bindings `commands_s3`); the hub's commands
    function refuses a campaign without it."""

    OTHERS_EVERY_S = 600          # how often the other deployments' index files are read (key collisions)
    # D-405: a campaign whose inputs (Publisher.input_fingerprint) have not changed since its last good publish is not
    # rebuilt, once that publish began SETTLE_S after the newest input change (time-derived views such as conductor
    # liveness have settled by then); one such campaign per cycle, the longest unpublished, is rebuilt anyway after
    # REFRESH_S (figures computed from the current time, e.g. the spend of stacks kept up, move that slowly)
    SETTLE_S = 1800
    REFRESH_S = 6 * 3600

    def __init__(self, bindings, bucket, out, explain_static=None, deployment=None, final=False):
        if deployment is not None and (not DEPLOYMENT.match(str(deployment)) or deployment == "hub"):
            raise ValueError("bad deployment id %r (2 to 21 of a-z 0-9, no '-', not 'hub')" % deployment)
        self.bindings, self.bucket, self.explain_static = bindings, bucket, explain_static
        self.deployment, self.final = deployment, bool(final)
        self.out = Path(out) if out else Path(yaml.safe_load(open(bindings))["home"]) / "mc" / "out"
        self.pubs = {}
        self.index = Publisher(bindings, bucket, str(self.out), explain_static=None,
                               prefix=INDEX_PREFIX if deployment else "data/")
        self._others = (0.0, {})
        self._closed = set()      # keys whose controls marker this process has removed
        self._placeholder = set()  # hub keys published for the bindings' campaign before the engine registered one
        self._cycled = False      # D-405: a first cycle writes the index after each campaign it publishes

    def skip_reason(self, p, fp, newest) -> str | None:
        """D-405: why campaign publisher `p` need not rebuild its documents this cycle, or None when it must: never
        in a final publish, before its first good publish (no errors, every document uploaded), when its inputs
        changed since that publish, or when that publish began less than SETTLE_S after the newest input change."""
        last = getattr(p, "_pub", None)
        if self.final or fp is None or not last or not last["ok"] or last["fp"] != fp or p._unsent:
            return None
        if last["at"] - newest < self.SETTLE_S:
            return None
        return "inputs unchanged since %s" % iso(newest)

    def key(self, cid) -> str:
        return campaign_key(self.deployment, cid) if self.deployment else cid

    def engine_commands(self, c) -> str | None:
        """`commands_s3` of the bindings file the campaign's engine reads: its own (an engine instance), else the
        controller's."""
        try:
            root = yaml.safe_load(open(self.bindings)) or {}
            ob = Publisher.own_bindings(c, root)
            b = (yaml.safe_load(open(ob)) or {}) if ob else root
        except (OSError, yaml.YAMLError):
            return None
        return b.get("commands_s3")

    def claimed_elsewhere(self) -> dict:
        """key -> deployment for every campaign another deployment's index file lists (read every 10 minutes)."""
        if not (self.deployment and self.bucket):
            return {}
        t, have = self._others
        if have is not None and time.time() - t < self.OTHERS_EVERY_S and t:
            return have
        s3, out = self.index.home_s3(), {}
        for pg in s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=INDEX_PREFIX):
            for o in pg.get("Contents", []):
                dep = o["Key"][len(INDEX_PREFIX):]
                if not dep.endswith(".json") or dep[:-5] == self.deployment:
                    continue
                doc = _s3_json(s3, self.bucket, o["Key"]) or {}
                for r in doc.get("campaigns") or []:
                    out[str(r.get("id"))] = dep[:-5]
        self._others = (time.time(), out)
        return out

    def set_controls(self, p, key, open_):
        """data/<key>/controls.json while the campaign's run controls are open, removed otherwise."""
        if open_:
            self._closed.discard(key)
            p.put("controls", {"open": True, "commands": "commands/%s/" % key})
            return
        if key in self._closed:
            return
        (p.out / "controls.json").unlink(missing_ok=True)
        p._hash.pop("controls", None)
        p._hash.pop("raw:controls", None)
        if self.bucket:
            p.home_s3().delete_object(Bucket=self.bucket, Key="data/%s/controls.json" % key)
        self._closed.add(key)

    def cycle(self):
        t0 = time.time()
        reg = read_registry(self.bindings)
        res, errors = {}, []
        try:
            others = self.claimed_elsewhere()
        except Exception as e:  # noqa: BLE001  the other index files are checked again next cycle
            others = self._others[1] or {}
            errors.append("index files of other deployments: %s: %s" % (type(e).__name__, str(e)[:200]))
        now = iso()
        keys_now = set()
        for c in reg["campaigns"]:
            try:
                keys_now.add(self.key(c["id"]))
            except ValueError:
                pass
        for k in sorted(self._placeholder - keys_now):
            # before its engine first registers, a controller publishes its bindings' campaign id; once the
            # registry names the real campaign, that placeholder's documents go (in the hub only its own prefix)
            try:
                self.drop_key(k)
                self._placeholder.discard(k)
            except Exception as e:  # noqa: BLE001  retried next cycle
                errors.append("placeholder %s: %s: %s" % (k, type(e).__name__, str(e)[:200]))
        items = []
        for i, c in enumerate(reg["campaigns"]):
            try:
                k = self.key(c["id"])
            except ValueError as e:
                errors.append(str(e))
                continue
            if k in others:
                res[c["id"]] = {"errors": ["refused: key %s is listed by deployment %s" % (k, others[k])]}
                errors.append("campaign %s not published: key %s is listed by deployment %s" % (c["id"], k, others[k]))
                continue
            p = self.pubs.get(k)
            stable = {kk: v for kk, v in c.items() if kk not in ("last_poll_at", "active")}
            if p is not None and p.entry_key == stable:
                p.entry = c                       # only the poll time or the active flag moved
            if p is None or p.entry_key != stable:
                old = p
                p = Publisher(self.bindings, self.bucket, str(self.out / k), explain_static=self.explain_static,
                              entry=c, prefix="data/%s/" % k)
                if old is not None:          # keep the series and caches across registry updates
                    for kk in ("series", "domain", "hosts", "last_key", "results", "_totals", "_hash", "_explain_at",
                               "_fails", "_unsent", "_explain_missing"):
                        setattr(p, kk, getattr(old, kk))
                p.entry_key = stable
                self.pubs[k] = p
            if self.deployment:
                p.key, p.deployment = k, self.deployment
                p.ended_at = (campaign_end(p.state_path) or now) if self.final else None
                if c.get("source"):
                    self._placeholder.add(k)
            p.truth_path = self.out.parent / "truth" / ("%s.json" % c["id"])
            p.campaign_ids = tuple(x["id"] for x in reg["campaigns"])
            try:
                fp = p.input_fingerprint()
            except Exception as e:  # noqa: BLE001  inputs that cannot be read: the campaign is rebuilt
                fp = (None, time.time())
                errors.append("inputs of %s: %s: %s" % (c["id"], type(e).__name__, str(e)[:200]))
            items.append((i, c, k, p, fp))
        # D-405: unchanged campaigns are not rebuilt (skip_reason); the longest unpublished of them is after REFRESH_S
        skip = {k: self.skip_reason(p, *fp) for _, _, k, p, fp in items}
        due = [(p._pub["at"], k) for _, _, k, p, _ in items if skip[k] and time.time() - p._pub["at"] >= self.REFRESH_S]
        if due:
            skip[min(due)[1]] = None
        leases = reg["leases"]
        if self.deployment:
            leases = []
            for le in reg["leases"]:
                le = dict(le)
                try:
                    le["leased_to_key"] = self.key(le.get("leased_to"))
                except (ValueError, TypeError):
                    le["leased_to_key"] = None
                leases.append(le)
        first = not self._cycled and not self.final
        done = {}
        try:        # D-407; before the campaigns, so that every index written this cycle (D-405) names the builder
            bkey = self.publish_builder([], {c["id"] for c in reg["campaigns"]})
        except Exception as e:  # noqa: BLE001  retried next cycle; never stops the campaign documents
            bkey = None
            errors.append("builder %s: %s" % (type(e).__name__, str(e)[:200]))
        # the campaign whose inputs changed last first: after a (re)start, the live campaigns' documents and their
        # index rows are published before the long rebuild of the finished ones (the index is written after each)
        for i, c, k, p, fp in sorted(items, key=lambda x: (-x[4][1], x[0])):
            if skip[k]:
                res[c["id"]] = {"skipped": skip[k], "published_at": iso(p._pub["at"]), "seconds": 0.0}
            else:
                t1 = time.time()
                try:
                    res[c["id"]] = p.cycle()
                except Exception as e:  # noqa: BLE001  one campaign's error never stops the others
                    res[c["id"]] = {"errors": ["%s: %s" % (type(e).__name__, str(e)[:200])]}
                p._pub = {"fp": fp[0], "at": t1,
                          "ok": fp[0] is not None and not res[c["id"]].get("errors") and not p._unsent}
            st = read_json(p.status_path) or {}
            jobs = st.get("jobs") or []
            row = {"id": k, "active": c.get("active", True), "engine_unit": c.get("engine_unit"),
                   "started_at": c.get("started_at"), "last_poll_at": c.get("last_poll_at") or st.get("checked"),
                   "engine_checked": st.get("checked") or st.get("generated_at"), "jobs": len(jobs),
                   "running": sum(1 for j in jobs if j.get("phase") in ("running", "trials"))}
            if p.summaries_listing:        # D-366: the multi-campaign summaries this campaign is in
                row["summaries"] = p.summaries_listing
            # the run controls are open while the campaign's engine reads commands/<key>/ of this bucket
            open_ = bool(self.bucket) and not self.final and \
                self.engine_commands(c) == "s3://%s/commands/%s/" % (self.bucket, k)
            row["controls"] = open_
            if bkey:
                row["builder"] = bkey
            if self.deployment:
                status = campaign_state(jobs, c.get("active", True), self.final)
                ends = [str(j.get("ended")) for j in jobs if j.get("ended")]
                row.update(campaign=c["id"], deployment=self.deployment, status=status,
                           ended_at=p.ended_at if self.final else (max(ends) if status == "done" and ends else None))
            try:
                self.set_controls(p, k, open_)
            except Exception as e:  # noqa: BLE001  retried next cycle
                errors.append("controls marker %s: %s: %s" % (k, type(e).__name__, str(e)[:200]))
            done[i] = row
            if first and len(done) < len(items):
                self.write_index([done[x] for x in sorted(done)], leases, reg["registry"])
        self.write_index([done[x] for x in sorted(done)], leases, reg["registry"])
        self._cycled = True
        return {"campaigns": res, "seconds": round(time.time() - t0, 2), "errors": errors or None}

    def write_index(self, rows, leases, registry):
        """The campaign list: this deployment's index file in a hub, else data/campaigns.json. `generated` is the
        time it is written (the hub marks a deployment whose index is older than 15 minutes stale)."""
        live = [r for r in rows if r["active"]] or rows
        default = max(live, key=lambda r: (r["running"] > 0, r["last_poll_at"] or ""))["id"] if live else None
        doc = {"generated": iso(), "campaigns": rows, "default": default, "leases": leases, "registry": registry}
        if self.deployment:
            doc.update(deployment=self.deployment, final=self.final)
            self.index.put(self.deployment, doc)
            # the controller's tunnel mode reads the list locally (deploy/mc.sh): commands go to the local inbox
            self.index.write_atomic("campaigns", json.dumps(dict(doc, campaigns=[
                dict(r, controls=r["status"] != "ended") for r in rows]), default=str, sort_keys=True))
        else:
            self.index.put("campaigns", doc)

    def publish_builder(self, rows, ids) -> str | None:
        """D-407: the controller's combined-summary builder, when its heartbeat (<home>/combined/www/builds.json) is
        under BUILDER_FRESH_S old: its document as data/<builder key>/builds.json, the builder key on every campaign
        row (`builder`), and the controls marker data/<builder key>/controls.json, which the hub commands function
        needs before it queues a command under commands/<builder key>/. Otherwise the marker is removed and the
        rows carry no key. Returns the key while the builder is live."""
        key = builder_key(self.deployment)
        if key in ids:
            raise ValueError("a registered campaign is named %s" % key)
        src = Path(self.index.root_home) / "combined" / "www" / "builds.json"
        doc = read_json(src) or {}
        hb = doc.get("heartbeat")
        try:
            age = time.time() - dt.datetime.fromisoformat(str(hb).replace("Z", "+00:00")).timestamp()
        except ValueError:
            age = None
        fresh = doc.get("key") == key and age is not None and -60 < age < BUILDER_FRESH_S and not self.final
        p = self.pubs.get(key)
        if p is None and (fresh or src.is_file()):
            p = Publisher(self.bindings, self.bucket, str(self.out / key), explain_static=None, prefix="data/%s/" % key)
            self.pubs[key] = p
        if p is None:
            return None
        if fresh:
            keep = {k: doc.get(k) for k in ("key", "heartbeat", "timeout_s", "current", "history", "entries")}
            p.put("builds", keep)
            for r in rows:
                r["builder"] = key
        self.set_controls(p, key, fresh and bool(self.bucket))
        return key if fresh else None

    def drop_key(self, k):
        """Delete every object under data/<k>/ (one of this deployment's own keys) and its local documents."""
        s3 = self.index.home_s3()
        for pg in s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix="data/%s/" % k):
            objs = [{"Key": o["Key"]} for o in pg.get("Contents", [])]
            for i in range(0, len(objs), 1000):
                s3.delete_objects(Bucket=self.bucket, Delete={"Objects": objs[i:i + 1000], "Quiet": True})
        self.pubs.pop(k, None)

    def clean(self, replace_ended=False) -> dict:
        """Delete this deployment's own documents from the hub before a (re)install: every key its index file lists
        and every key of the campaigns registered now, then its index file. Keys another deployment lists are kept.
        An index file marked final (a deployment of the same id that was torn down) is kept unless replace_ended."""
        if not self.deployment or not self.bucket:
            raise ValueError("clean needs --deployment and --bucket")
        s3 = self.index.home_s3()
        own = _s3_json(s3, self.bucket, INDEX_PREFIX + self.deployment + ".json")
        if (own or {}).get("final") and not replace_ended:
            return {"refused": "deployment %s has ended runs kept in the hub (data/index/%s.json is final); use "
                               "another deployment id or remove them with deploy/mc-hub.sh forget"
                               % (self.deployment, self.deployment)}
        keys = {str(r.get("id")) for r in (own or {}).get("campaigns") or []
                if KEY.match(str(r.get("id"))) and str(r.get("id")).startswith(self.deployment + "-")}
        for c in read_registry(self.bindings)["campaigns"]:
            keys.add(self.key(c["id"]))
        self._others = (0.0, {})
        others = self.claimed_elsewhere()
        n, kept = 0, sorted(k for k in keys if k in others)
        for k in sorted(keys - set(kept)):
            for pg in s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix="data/%s/" % k):
                objs = [{"Key": o["Key"]} for o in pg.get("Contents", [])]
                for i in range(0, len(objs), 1000):
                    s3.delete_objects(Bucket=self.bucket, Delete={"Objects": objs[i:i + 1000], "Quiet": True})
                n += len(objs)
        s3.delete_object(Bucket=self.bucket, Key=INDEX_PREFIX + self.deployment + ".json")
        return {"deleted_objects": n, "keys": sorted(keys - set(kept)), "kept_listed_elsewhere": kept or None}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="obench-mc-publish")
    ap.add_argument("--bindings", required=True)
    ap.add_argument("--bucket", default=os.environ.get("MC_BUCKET"))
    ap.add_argument("--out")
    ap.add_argument("--explain-static", help="tools/workloads_appendix.py --json output")
    ap.add_argument("--interval", type=float, default=60)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--deployment", help="hub mode (D-109): publish under <deployment>-<campaign> keys and the "
                    "deployment's own index file data/index/<deployment>.json")
    ap.add_argument("--final", action="store_true", help="hub mode: one last publish that marks every campaign "
                    "ended and closes its run controls (deploy/down.sh); implies --once")
    ap.add_argument("--clean-only", action="store_true", help="hub mode: delete this deployment's own documents "
                    "and index file, then exit (publisher-install.sh, before the publisher starts)")
    ap.add_argument("--replace-ended", action="store_true", help="with --clean-only: also when the index is final")
    a = ap.parse_args(argv)
    if (a.final or a.clean_only) and not a.deployment:
        ap.error("--final and --clean-only need --deployment")
    p = MultiPublisher(a.bindings, a.bucket, a.out, explain_static=a.explain_static, deployment=a.deployment,
                       final=a.final)
    if a.clean_only:
        r = p.clean(a.replace_ended)
        print("%s clean %s" % (iso(), json.dumps(r)), flush=True)
        return 3 if r.get("refused") else 0
    while True:
        t0 = time.time()
        try:
            r = p.cycle()
            print("%s publish %s" % (iso(), json.dumps(r)), flush=True)
        except Exception as e:  # noqa: BLE001  keep publishing; the dashboard shows the data age
            if a.final:
                raise
            print("%s publish error %s: %s" % (iso(), type(e).__name__, e), flush=True)
        if a.once or a.final:
            return 0
        time.sleep(max(5.0, a.interval - (time.time() - t0)))


if __name__ == "__main__":
    sys.exit(main())
