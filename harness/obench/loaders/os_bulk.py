# SPDX-License-Identifier: Apache-2.0
"""OpenSearch loader: canonical Parquet -> `_bulk` NDJSON in bodies up to 10 MB, one process per file, files in
manifest order. Request-level 429s are retried with exponential backoff. A failed item is handled by its error type
(D-176, ITEM_RULES): 429 items and items whose type says nothing was stored (rejected execution, circuit breaker,
out_of_memory_exception) are re-sent alone, with backoff (429 items until accepted, bounded; the others for at most
ITEM_RETRY_ROUNDS rounds); an engine_exception or any other 5xx item may or may not have been stored, so the load
stops (AmbiguousBulkError) and the item counts as unresolved; a 4xx item error (mapping, parse) is never re-sent.
A whole bulk answered 502, or whose connection the server closed before any response or that was never sent because
the connection could not be opened (D-278, NO_RESPONSE_RESEND), is sent again up to BULK_RESEND_TRIES times within
the client's cap (ResendBudget); a bulk that timed out waiting for its answer, any other bulk without a response, a
bulk answered 503 or 504, or a re-sent one past the tries or the cap, stops the load (D-174). Every
request, every attempt and every failed item is recorded by the client (bulks-*.jsonl, items-*.jsonl); the row check
(G-03) decides whether a re-send stored anything twice. The attribute values the index cannot take as they are
(`unmapped`) are counted too.

Before a load the pre-load check (preload_check, obench.loaders.layoutcheck) must find no attribute key the index
layout cannot hold. The row check (G-03, obench.rowcheck) runs in PPL, because the Optimized engine has no `_count`
API. After every load: G-21 (merge_check) and G-22 (mapping_check, the live mapping of each loaded index against its
schema file's rules, obench.osmapping).
"""
from __future__ import annotations

import json
import os
import time
from multiprocessing import get_context
from pathlib import Path

import pyarrow.parquet as pq

from .. import osmapping
from ..backends.conninfo import RecordFile
from ..backends.ppl import OsHttp, os_http
from ..ossettings import REUSE_SKIP, UNSET_UNLESS_BODY, _flat, settings_diff  # noqa: F401  (D-249; re-exported)
from ..env import REPO, names
from .osdocs import docs
from .w2docs import docs as w2docs           # D-308: the W2 documents (a module of their own)

BULK_BYTES = 10 * 1024 * 1024
TARGETS = {"logs": ("os_logs", "logs", osmapping.FILES["logs"]),
           "spans": ("os_spans", "spans", osmapping.FILES["spans"])}
SCHEMA_DIR = REPO / "schemas" / "opensearch"
# D-308: the W2 index (obench.w2schema) is not in TARGETS: TARGETS stays the W1 loader's targets, which the W1 reuse
# check and reports list; spec() gives the (name key, document shape, schema file) of either
W2_TARGET = ("os_w2", "w2", "w2/obench-w2-index.json")


# D-352: W2 rows (about 1 KB of message text each) are read 2,000 at a time: with 20,000-row batches one loader
# process grew to about 1.5 GB on a stack client (pyarrow 18), so the 48 loader processes a client runs at the frozen
# setting did not fit its 61 GiB; with 2,000-row batches and the Arrow pool released after each file, 0.47 GB.
# W1 files keep 20,000-row batches (their documents and bulks do not change either way).
W2_BATCH_ROWS = 2000


def spec(target: str) -> tuple:
    return W2_TARGET if target == "w2" else TARGETS[target]


CREATED_FILE = "created-indices.json"     # D-390: each created index with its settings check
CREATED_READS, CREATED_READ_PAUSE_S = 5, 2.0     # D-396: reads of a new index's settings that answers 404


def run_targets(env: dict) -> dict:
    """D-379: {target: name key} of the OS-OPT indexes a run of the env's workload reads: the W2 index on W2, the
    logs and spans indexes otherwise."""
    if (env or {}).get("workload") == "w2":
        return {"w2": W2_TARGET[0]}
    return {t: k for t, (k, _, _) in TARGETS.items()}


def runs_no_pipeline(env: dict, target: str) -> bool:
    """D-379: the target's layout has no ingest pipeline (ch-exact-np logs, D-375; improved-np spans, D-377), so a live
    index.default_pipeline on it means the index was created from another layout."""
    from .. import oslayout, osspans
    if target == "logs":
        return oslayout.of(env) in oslayout.NO_PIPELINE        # D-416: ch-exact-gen has none either
    if target == "spans":
        return osspans.of(env) in osspans.NO_PIPELINE
    return False


def layout(env: dict, manifest: dict | None = None) -> str:
    """The index layout a load uses (D-164, obench.osmapping): the dataset manifest's when given, which must agree
    with the run's (env); else the run's, and a run that names none raises (osmapping.run_layout)."""
    if manifest is None:
        return osmapping.run_layout(env)
    run = osmapping.env_layout(env)
    ds = osmapping.layout_of(manifest)
    if run and run != ds:
        raise RuntimeError("the dataset needs the %s index layout, the run's indexes have the %s layout" % (ds, run))
    return ds


def index_body(env: dict, target: str, layout_: str | None = None) -> dict:
    """The index body as written in the schema file of the layout (shards, replicas and every setting included);
    T1 tuning settings (env `tuning`, empty in T0) are added on top. D-308: the W2 index body is obench.w2schema's
    (the current logs index's settings without its sort, plus the W2 file)."""
    from .. import caches, oslayout, osspans
    if target == "w2":
        from .. import w2schema
        body = w2schema.os_body(layout_=w2schema.layout(env))       # D-416
    elif target == "spans" and osspans.is_improved(env):            # D-320, D-377: the Improved spans index file
        body = osspans.body(names(env)["os_spans"], osspans.of(env))
    elif target == "logs" and oslayout.is_chexact(env):             # D-367, D-375: the ch-exact logs index file
        body = oslayout.chexact_body(names(env)["os_logs"], oslayout.of(env))
    else:
        body = osmapping.body(TARGETS[target][1], layout_ or layout(env))
    body.setdefault("settings", {})
    from ..tuning import os_create_settings
    body["settings"].update(os_create_settings(env, target))     # T1 only: env `tuning` (empty in T0)
    body["settings"].update(caches.create_settings(env))         # D-321: the run's cache policy ({} by default)
    add = override_settings(env, target, body["settings"])
    if add:                                                       # D-446: a rerun's index settings, on top
        body["settings"].update(add)
    return body


def override_settings(env: dict, target: str, layout_settings: dict) -> dict:
    """D-446: the index settings a rerun's load-setting override adds to the create body of `target`'s index ({}
    when none). Refused (ValueError, before any index is created) for a key the layout's body sets itself, which the
    override would replace, and for the daily logs layout, whose day indices the template creates at the first row of
    each day, after the created-indices check (D-390) that reads the settings back."""
    from .. import loadoverride, oslayout
    add = loadoverride.index_settings(env)
    if not add:
        return {}
    if target == "logs" and oslayout.logs_name(env):
        raise ValueError("loader override os_index_settings: the daily logs layout creates its day indices from a "
                         "template after the created-indices check (D-390), which could not read them back; not "
                         "applied")
    have = {k if k.startswith("index.") else "index." + k for k in _flat(layout_settings)}
    clash = sorted(k for k in add if k in have)
    if clash:
        raise ValueError("loader override os_index_settings: the %s index layout sets %s itself; an override never "
                         "replaces a layout setting" % (target, ", ".join(clash)))
    return add


AMBIGUOUS = (0, 502, 503, 504)     # no response or a gateway error: the bulk may or may not have been applied
BULK_RESEND = (502,)               # D-176: a whole bulk answered 502 is sent again (at most BULK_RESEND_TRIES times)
# D-278: a bulk without a response (code 0) is sent again like a 502 when the exception the client got says the server
# closed the connection before any response (`closed`) or that the connection was never opened (`connect`: nothing
# was sent), obench.backends.pool.transport_kind; a read timeout (`timeout`) or any other failure (`other`) stops it
NO_RESPONSE_RESEND = ("closed", "connect")
NO_RESPONSE_STATUS = {"closed": "no response (connection closed)", "connect": "not sent (connection failed)"}
BULK_RESEND_TRIES = 3
BULK_RESEND_WAIT_S = (2.0, 4.0, 8.0)
# per client loader: a 502 or no-response re-send (D-278) is allowed while the client's re-sent bulks stay under
# min(BULK_RESEND_CAP, max(BULK_RESEND_FLOOR, bulks sent by the client // 100)); a load runs on two clients, so at most
# 100 bulks per load and, past the first 1,000 bulks of a client, at most 1% of them (D-176)
BULK_RESEND_CAP = 50
BULK_RESEND_FLOOR = 10

# D-176: what a failed bulk item says about the item, by its error type, and what the loader does with it.
#   resend: nothing of the item was stored; it is sent again alone, with backoff, and the load goes on
#   stop:   the item may or may not have been stored; the load stops and the item counts as unresolved
#   error:  the item was refused and is never stored (a mapping or parse error); it counts as failed, not re-sent
ITEM_RULES = {
    "es_rejected_execution_exception": (
        "resend", "the write thread pool queue was full: the item was rejected before it was executed"),
    "opensearch_rejected_execution_exception": (
        "resend", "the write thread pool queue was full: the item was rejected before it was executed"),
    "circuit_breaking_exception": (
        "resend", "a memory circuit breaker refused the request before the item was indexed"),
    "too_many_requests": ("resend", "the node answered 429 for the item: it was not executed"),
    "out_of_memory_exception": (
        "resend", "the item's buffer could not be allocated before it was indexed; in s-dry-run-03 round 2 12,483 "
                  "such log items were re-sent and the logs row check (G-03) was exact"),
    "engine_exception": (
        "stop", "the shard engine failed after the item reached it (\"flush failed during preIndex\"); in s-dry-run-03 "
                "round 2 such span items, re-sent, were stored twice (792 rows more than the dataset)"),
}
ITEM_STATUS_RULES = {
    429: ("resend", "the node answered 429 for the item: it was not executed"),
    "4xx": ("error", "the item was refused (mapping, parse or conflict): it is never stored and is not re-sent"),
    "5xx": ("stop", "a server error of a type not listed above: the item may or may not have been stored"),
}
ITEM_RETRY_ROUNDS = 5              # re-send rounds per bulk for items that are not 429 (429 items: until attempt 10)


def item_rule(status: int, etype: str | None) -> tuple:
    """(action, reason) of a failed item (ITEM_RULES by error type first, then ITEM_STATUS_RULES by status)."""
    if (etype or "") in ITEM_RULES:
        return ITEM_RULES[etype]
    if status == 429:
        return ITEM_STATUS_RULES[429]
    if 400 <= status < 500:
        return ITEM_STATUS_RULES["4xx"]
    return ITEM_STATUS_RULES["5xx"]


def item_class(status: int, etype: str | None) -> str:
    """ok; 429 (re-sent until accepted, bounded); transient (any other `resend` item, ITEM_RETRY_ROUNDS rounds);
    stop (an ambiguous item: the load stops, D-176); error (never stored, not re-sent)."""
    if status < 300:
        return "ok"
    act = item_rule(status, etype)[0]
    if act == "resend":
        return "429" if status == 429 else "transient"
    return act


def clean_reason(r) -> str:
    """An item error reason without data values: quoted text and the field value preview are removed."""
    import re
    t = str(r or "")
    t = re.split(r"(?i)preview of field's value", t)[0]
    t = re.sub(r"'[^']*'", "'…'", t)
    t = re.sub(r'"[^"]*"', '"…"', t)
    return t.strip()[:200]


def item_failures(items) -> dict:
    """{"STATUS TYPE": n} of the failed items of one bulk response, and the first reason (clean_reason)."""
    by, first = {}, None
    for it in items or []:
        r = next(iter(it.values()))
        st = r.get("status", 200)
        if st < 300:
            continue
        e = r.get("error") if isinstance(r.get("error"), dict) else {}
        k = "%s %s" % (st, e.get("type") or "unknown")
        by[k] = by.get(k, 0) + 1
        if first is None and e.get("reason"):
            first = clean_reason(e.get("reason"))
    return {"by": by, "reason": first}


PREBUILT_ACTION = b'{"index":{}}'         # the action line of a pre-built body (prebuilt.ACTION without its newline)


def rechunk(bodies, limit: int):
    """D-446: the pre-built bodies (raw body, docs) cut again into bulks of at most `limit` bytes, as the Parquet
    path cuts its own (a pair that alone exceeds `limit` goes alone): every (action, document) pair of the input,
    in the input's order, each exactly once. A body that is not whole pairs of the pre-built action line and one
    document line, or whose pair count differs from its manifest's docs, raises ValueError before it is sent (the
    documents are JSON on one line each, so a newline always ends a line)."""
    buf, n, k = [], 0, 0
    for raw, nd in bodies:
        lines = raw.split(b"\n")
        if lines[-1] != b"" or (len(lines) - 1) % 2:
            raise ValueError("pre-built body is not whole action and document lines; not re-cut")
        lines.pop()
        if (len(lines) // 2) != nd:
            raise ValueError("pre-built body holds %d documents, its manifest says %d; not re-cut"
                             % (len(lines) // 2, nd))
        for j in range(0, len(lines), 2):
            if lines[j] != PREBUILT_ACTION:
                raise ValueError("pre-built body line %d is not the action line %s; not re-cut"
                                 % (j, PREBUILT_ACTION.decode()))
            pair = lines[j] + b"\n" + lines[j + 1] + b"\n"
            if buf and n + len(pair) > limit:
                yield b"".join(buf), k
                buf, n, k = [], 0, 0
            buf.append(pair)
            n += len(pair)
            k += 1
    if buf:
        yield b"".join(buf), k


class ResendBudget:
    """D-176, D-278: the whole-bulk re-sends (502, no response) of one client loader, shared by its processes through files in the
    client's progress directory (a lock file and one marker file per re-send). A re-send is allowed while the
    client's re-sends stay under min(BULK_RESEND_CAP, max(BULK_RESEND_FLOOR, bulks sent // 100)), the bulks sent
    being the lines of the client's request records. Without a progress directory the count is the process's own."""

    def __init__(self, progress=None, cap=None):
        # D-437: `cap` (loader.os_bulk_resend_cap of a rerun's load-setting override) replaces the rule's cap with a
        # fixed per-client number; None keeps the rule
        self.dir, self.n, self.cap = progress, 0, (int(cap) if cap else None)

    def limit(self, sent: int) -> int:
        return self.cap if self.cap else min(BULK_RESEND_CAP, max(BULK_RESEND_FLOOR, sent // 100))

    def _sent(self) -> int:
        n = 0
        for p in Path(self.dir).glob("bulks-*.jsonl"):
            try:
                with open(p, "rb") as f:
                    n += sum(1 for _ in f)
            except OSError:
                pass
        return n

    def allow(self) -> bool:
        if not self.dir:
            ok = self.n < (self.cap if self.cap else min(BULK_RESEND_CAP, BULK_RESEND_FLOOR))
            self.n += ok
            return ok
        import fcntl
        d = Path(self.dir) / "resend-502"
        d.mkdir(parents=True, exist_ok=True)
        with open(Path(self.dir) / "resend-502.lock", "a") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            used = len(list(d.iterdir()))
            cap = self.limit(self._sent())
            if used >= cap:
                return False
            (d / ("%d-%d" % (os.getpid(), used))).touch()
            return True


class AmbiguousBulkError(RuntimeError):
    """A bulk whose outcome is unknown. The target index has no row id, so which of its documents were applied
    cannot be read back; the load stops at once (the row check, G-03, would fail on the difference anyway).
    `info` (D-174): what the client recorded about it: file, index, bulk number, HTTP status, documents, latency and
    error text; `aborted` when the file stopped because another file of the client could not be resolved."""

    def __init__(self, msg, info=None):
        super().__init__(msg, info)          # both in args, so the exception keeps `info` across processes
        self.info = dict(info or {})

    def __str__(self):
        return str(self.args[0]) if self.args else ""


def _bulk_file(job):
    """Load one Parquet file. job = (path, shape, index, endpoint, region[, opts]); opts (optional): `progress`
    (directory: one JSON line per bulk request with its end time, latency, docs, bytes and status), `deadline`
    (epoch seconds: stop before the next bulk once passed; the file is then reported as partial), `bulk_bytes`,
    `layout` (the index layout of the documents, D-164; required for a Parquet file of any shape, a file without one
    raises) and `basic_auth_file` (D-171: an external domain's credentials file, OsHttp.auth_opts; absent: SigV4)."""
    path, shape, index, endpoint, region = job[:5]
    opts = job[5] if len(job) > 5 else {}
    limit = int(opts.get("bulk_bytes") or BULK_BYTES)
    deadline = opts.get("deadline")
    prog = None
    if opts.get("progress"):
        os.makedirs(opts["progress"], exist_ok=True)
        prog = RecordFile(open(os.path.join(opts["progress"], "bulks-%d.jsonl" % os.getpid()), "a", buffering=1))
    o = OsHttp(endpoint, region, **({"basic_auth_file": opts["basic_auth_file"]} if opts.get("basic_auth_file")
                                    else {}))     # D-171: an external domain's auth; else the SigV4 call as before
    abort_file = os.path.join(opts["progress"], "ABORT") if opts.get("progress") else None
    action = json.dumps({"index": {"_index": index}}).encode() + b"\n"
    pre = opts.get("prebuilt")              # {"entry": manifest file entry, "bucket": .., "prefix": ..}
    bulk_path = "/%s/_bulk" % index if pre else "/_bulk"   # pre-built bodies carry no index name
    # only what the loader reads back
    bulk_path += "?filter_path=errors%2Citems.%2A.status%2Citems.%2A.error.type%2Citems.%2A.error.reason"
    st = {"file": os.path.basename(path), "docs": 0, "bulks": 0, "retries_429": 0, "other_retries": 0,
          "item_retries_429": 0, "item_errors": 0, "error_samples": [], "bulk_bytes_max": 0,
          "item_retries_transient": 0, "item_failures": {}, "item_failure_reason": None,
          "item_resent": {}, "items_unresolved": 0, "bulks_resent_502": 0, "bulks_resent_no_response": 0,
          "retry_s": 0.0}
    budget = ResendBudget(opts.get("progress"), opts.get("resend_cap"))
    t0 = time.monotonic()
    buf, nbytes = [], 0

    items_out = None
    if opts.get("progress"):
        items_out = open(os.path.join(opts["progress"], "items-%d.jsonl" % os.getpid()), "a", buffering=1)

    def item_line(rec):
        """D-176: one line per failed item and per item accepted after a re-send (the full per-item list)."""
        if items_out:
            items_out.write(json.dumps(rec) + "\n")

    def post(body, retry_transient=False, last=False, meta=None):
        """POST one body; a whole-bulk 429 (nothing applied) is retried with backoff. An ambiguous outcome (no
        response, 502, 503, 504) is returned to the caller. `retry_transient`: the transient failed items of this
        response will be re-sent (items_retry), else they count as errors (items_err); `last`: no item of this
        response is re-sent, so its 429 items are errors too. `meta` goes into the request record (D-176: `resend`,
        `attempt`, `wait_s`, the bulk's file and number)."""
        delay, wait = 1.0, float((meta or {}).get("wait_s") or 0)
        for k429 in range(40):
            t1 = time.time()
            code, j = o.json("POST", bulk_path, body, timeout_s=300, ndjson=True)
            if prog and code not in AMBIGUOUS:     # an ambiguous request is recorded by flush()
                its = (j.get("items") or []) if isinstance(j, dict) and j.get("errors") else []
                cls = [item_class(r.get("status", 200), (r.get("error") or {}).get("type")
                                  if isinstance(r.get("error"), dict) else None)
                       for r in (next(iter(it.values())) for it in its)]
                n_tr = sum(1 for c in cls if c == "transient")
                n_stop = sum(1 for c in cls if c == "stop")
                stopping = n_stop > 0
                rec = {"t": round(time.time(), 3), "lat": round(time.time() - t1, 4), "index": index,
                       "docs": body.count(b"\n") // 2, "bytes": len(body), "code": code,
                       "items_429": 0 if (last or stopping) else sum(1 for c in cls if c == "429"),
                       "items_err": sum(1 for c in cls if c == "error") + (
                           0 if (retry_transient and not stopping) else n_tr) +
                       (sum(1 for c in cls if c == "429") if (last or stopping) else 0),
                       "items_retry": n_tr if (retry_transient and not stopping) else 0}
                if n_stop:
                    rec["items_unresolved"] = n_stop
                if its and any(c != "ok" for c in cls):
                    f = item_failures(its)
                    rec["failures"], rec["reason"] = f["by"], f["reason"]
                m = dict(meta or {})
                if k429:
                    m.update(resend=m.get("resend") or "429", attempt=k429, wait_s=round(delay / 2, 3))
                elif wait:
                    m["wait_s"] = round(wait, 3)
                rec.update({k: v for k, v in m.items() if v is not None})
                prog.write(json.dumps(rec) + "\n")
            if code == 429:
                st["retries_429"] += 1
                st["retry_s"] += delay + (time.time() - t1)
                time.sleep(delay)
                delay = min(delay * 2, 30)
                continue
            if code in AMBIGUOUS:
                st["other_retries"] += 1
                return code, dict(j or {}, _latency_s=round(time.time() - t1, 3), _t=round(time.time(), 3),
                                  _bytes=len(body))
            if (meta or {}).get("resend"):
                st["retry_s"] += wait + (time.time() - t1)
            return code, j
        return code, j

    def flush(raw=None):
        nonlocal buf, nbytes
        if raw is not None:                 # a pre-built body: split into lines only when items must be re-sent
            pending, nbytes = None, len(raw)
        elif not buf:
            return
        else:
            pending = buf
        if abort_file and os.path.exists(abort_file):
            try:
                why = open(abort_file).read(200)
            except OSError:
                why = ""
            if why.startswith("client "):       # D-195: written by the coordinator when another client stopped
                raise AmbiguousBulkError("load aborted: another client of this load could not be resolved exactly "
                                         "(%s)" % why, {"file": st["file"], "index": index, "aborted": True,
                                                        "bulk": st["bulks"], "stopped_by": why})
            raise AmbiguousBulkError("load aborted: another file of this client could not be resolved exactly",
                                     {"file": st["file"], "index": index, "aborted": True, "bulk": st["bulks"]})
        st["bulk_bytes_max"] = max(st["bulk_bytes_max"], nbytes)
        st["bulks"] += 1
        bulk_no = st["bulks"]
        tr_rounds, tries = 0, 0             # tries: whole-bulk re-sends of this bulk (502, no response)
        ids, last_err = None, {}            # item positions of `pending` in the bulk, the last error of each
        meta = {"file": st["file"], "bulk": bulk_no}
        attempt = 0
        while attempt < 10:
            body = raw if pending is None else b"".join(pending)
            code, j = post(body, retry_transient=tr_rounds < ITEM_RETRY_ROUNDS and attempt < 9, last=attempt == 9,
                           meta=meta)
            if pending is None and (code == 0 or code >= 300 or j.get("errors")):
                pending = [x + b"\n" for x in raw.rstrip(b"\n").split(b"\n")]
            if ids is None:
                ids = list(range(len(pending) // 2)) if pending is not None else []
            kind = j.get("transport") if code == 0 else None
            resendable = code in BULK_RESEND or kind in NO_RESPONSE_RESEND
            if resendable and tries < BULK_RESEND_TRIES and budget.allow():
                # D-176: a whole bulk answered 502 is sent again, at most BULK_RESEND_TRIES times per bulk and within
                # the client's cap; D-278: so is one whose connection closed without a response, or that was never
                # sent; G-03 then tells whether any of its documents had been stored already
                wait = BULK_RESEND_WAIT_S[min(tries, len(BULK_RESEND_WAIT_S) - 1)]
                tries += 1
                st["bulks_resent_502" if code else "bulks_resent_no_response"] += 1
                err = str(j.get("error") or j.get("_text") or "")[:300]
                if prog:
                    prog.write(json.dumps({"t": j.get("_t"), "lat": j.get("_latency_s"), "index": index,
                                           "docs": len(pending) // 2, "bytes": j.get("_bytes", 0), "code": code,
                                           "items_429": 0, "items_err": 0, "file": st["file"], "bulk": bulk_no,
                                           "attempt": tries - 1, "outcome": "re-sent", "error": err,
                                           **({"transport": kind} if kind else {})}) + "\n")
                time.sleep(wait)
                meta = {"file": st["file"], "bulk": bulk_no, "resend": kind or "502", "attempt": tries,
                        "wait_s": wait}
                continue
            if code in AMBIGUOUS:
                # the index has no row id: which documents of this bulk were applied cannot be read back
                why = "unresolved" if not resendable else (
                    "unresolved after %d re-sends" % tries if tries >= BULK_RESEND_TRIES
                    else "unresolved: the client's re-send cap was reached")
                st.setdefault("ambiguous", []).append({"code": code, "docs": len(pending) // 2,
                                                       "error": str(j.get("error") or j.get("_text") or "")[:300],
                                                       "latency_s": j.get("_latency_s"), "outcome": why,
                                                       **({"transport": kind} if kind else {})})
                info = {"file": st["file"], "index": index, "bulk": bulk_no, "code": code,
                        "docs": len(pending) // 2, "latency_s": j.get("_latency_s"), "t": j.get("_t"),
                        "error": st["ambiguous"][-1]["error"], "outcome": why,
                        **({"transport": kind} if kind else {})}
                if prog:            # D-174: the file, the bulk number and the error text, as the client saw them
                    prog.write(json.dumps({"t": j.get("_t"), "lat": j.get("_latency_s"), "index": index,
                                           "docs": len(pending) // 2, "bytes": j.get("_bytes", 0), "code": code,
                                           "items_429": 0, "items_err": 0, "file": st["file"],
                                           "bulk": bulk_no, "error": info["error"],
                                           **({"transport": kind} if kind else {}),
                                           **({"attempt": tries, "outcome": why} if tries or resendable
                                              else {})}) + "\n")
                if abort_file:
                    open(abort_file, "w").write(st["file"])
                raise AmbiguousBulkError("%s: bulk of %d documents answered %s; its outcome cannot be checked "
                                         "without a row id (%s)" % (index, len(pending) // 2,
                                                                    NO_RESPONSE_STATUS.get(kind, code), why), info)
            if code >= 300:
                st["item_errors"] += len(pending) // 2
                st["error_samples"].append(str(j)[:500])
                break
            now_t = round(time.time(), 3)
            if not j.get("errors"):
                for pos in ids:
                    if pos in last_err:
                        item_line({"t": now_t, "index": index, "file": st["file"], "bulk": bulk_no, "item": pos,
                                   "attempt": attempt, "action": "accepted after re-send", "first": last_err[pos]})
                break
            retry, rids, n_tr = [], [], 0
            can_tr = tr_rounds < ITEM_RETRY_ROUNDS and attempt < 9
            f = item_failures(j["items"])
            for k_, v in f["by"].items():
                st["item_failures"][k_] = st["item_failures"].get(k_, 0) + v
            if f["reason"] and not st["item_failure_reason"]:
                st["item_failure_reason"] = f["reason"]
            classes = []
            for k, it in enumerate(j["items"]):
                r = next(iter(it.values()))
                s = r.get("status", 200)
                e = r.get("error") if isinstance(r.get("error"), dict) else {}
                classes.append((s, e, item_class(s, e.get("type"))))
            stopping = any(c == "stop" for _, _, c in classes)
            unresolved = []
            for k, (s, e, c) in enumerate(classes):
                pos = ids[k] if k < len(ids) else k
                key = "%s %s" % (s, e.get("type") or "unknown")
                if c == "ok":
                    if pos in last_err:
                        item_line({"t": now_t, "index": index, "file": st["file"], "bulk": bulk_no, "item": pos,
                                   "attempt": attempt, "action": "accepted after re-send", "first": last_err[pos]})
                    continue
                act = None
                if c == "stop":
                    act = "unresolved"
                    unresolved.append((pos, key))
                elif not stopping and (c == "429" or (c == "transient" and can_tr)):
                    act = "re-sent"
                    retry += pending[2 * k: 2 * k + 2]
                    rids.append(pos)
                    last_err[pos] = key
                    if c == "transient":
                        n_tr += 1
                    st["item_resent"][key] = st["item_resent"].get(key, 0) + 1
                else:
                    act = "not stored"
                    st["item_errors"] += 1
                    if len(st["error_samples"]) < 5:
                        st["error_samples"].append(json.dumps({"status": s, "type": e.get("type"),
                                                               "reason": clean_reason(e.get("reason"))})[:500])
                item_line({"t": now_t, "index": index, "file": st["file"], "bulk": bulk_no, "item": pos,
                           "attempt": attempt, "status": s, "type": e.get("type"),
                           "reason": clean_reason(e.get("reason")), "action": act})
            if unresolved:
                # D-176: an item that may or may not have been stored (engine_exception, another 5xx): the load stops
                st["items_unresolved"] += len(unresolved)
                by = {}
                for _, key in unresolved:
                    by[key] = by.get(key, 0) + 1
                info = {"file": st["file"], "index": index, "bulk": bulk_no, "code": code, "items": by,
                        "docs": len(unresolved), "t": now_t, "outcome": "unresolved",
                        "error": f["reason"] or ", ".join(sorted(by))}
                st.setdefault("ambiguous", []).append({"code": code, "docs": len(unresolved), "items": by,
                                                       "error": info["error"], "outcome": "unresolved"})
                if abort_file:
                    open(abort_file, "w").write(st["file"])
                raise AmbiguousBulkError("%s: %d items of bulk %d answered %s; they may or may not have been stored "
                                         "(D-176), so the load stops" % (index, len(unresolved), bulk_no,
                                                                         ", ".join(sorted(by))), info)
            if not retry:
                break
            st["item_retries_429"] += len(retry) // 2 - n_tr
            st["item_retries_transient"] += n_tr
            if n_tr:
                tr_rounds += 1
            pending, ids = retry, rids
            wait = min(2 ** attempt, 30)
            time.sleep(wait)
            attempt += 1
            meta = {"file": st["file"], "bulk": bulk_no, "resend": "items", "attempt": attempt, "wait_s": wait}
        else:
            st["item_errors"] += len(pending) // 2
        buf, nbytes = [], 0

    st["partial"] = False
    if pre:
        from .prebuilt import iter_bodies
        bodies = iter_bodies({"region": region}, pre["entry"], pre["bucket"], pre["prefix"])
        if pre.get("rechunk_bytes"):        # D-446: a rerun's bulk size: the same documents, in bulks of that size
            bodies = rechunk(bodies, int(pre["rechunk_bytes"]))
        for raw, nd in bodies:
            if deadline and time.time() >= deadline:
                st["partial"] = True
                break
            flush(raw)
            st["docs"] += nd
        buf, nbytes = [], 0
        st["wall_s"] = round(time.monotonic() - t0, 3)
        st["index"] = index
        st["prebuilt"] = pre["entry"]["path"]
        if prog:
            prog.close()
        if items_out:
            items_out.close()
        st["retry_s"] = round(st["retry_s"], 3)
        return st
    lay = opts.get("layout")
    if not lay and shape != "w2":          # D-360: the W2 documents (w2docs) have no W1 index layout
        raise RuntimeError("%s: the load names no index layout (opts layout, D-164)" % path)
    pf = pq.ParquetFile(path)
    from collections import Counter
    unmapped = Counter()
    for batch in pf.iter_batches(batch_size=W2_BATCH_ROWS if shape == "w2" else 20000):
        if deadline and time.time() >= deadline:
            st["partial"] = True
            break
        for doc in (w2docs(batch) if shape == "w2" else docs(batch, shape, unmapped, lay)):
            # allow_nan=False: no NaN or Infinity in a body (D-164; the documents never hold one)
            line = json.dumps(doc, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode() + b"\n"
            if buf and nbytes + len(line) + len(action) > limit:
                flush()
                if deadline and time.time() >= deadline:
                    st["partial"] = True
                    break
            buf += [action, line]
            nbytes += len(action) + len(line)
            st["docs"] += 1
        if st["partial"]:
            break
    if st["partial"]:
        st["docs"] -= len(buf) // 2          # the unsent tail of a stopped file is not loaded
        buf, nbytes = [], 0
    flush()
    if shape == "w2":                         # D-352: hand the file's Arrow buffers back before the next file
        import pyarrow as pa
        pa.default_memory_pool().release_unused()
    st["wall_s"] = round(time.monotonic() - t0, 3)
    st["index"] = index
    st["unmapped"] = dict(unmapped)
    if prog:
        prog.close()
    if items_out:
        items_out.close()
    st["retry_s"] = round(st["retry_s"], 3)
    return st


def merge_check(env: dict, indices: list, http=None) -> dict:
    """G-21 (D-146, D-149, D-179): the primaries' merge and segment stats of each loaded index, and the segment count
    of each primary shard. On a composite (Parquet) index a merge that fails is counted only in
    `merges.unreferenced_file_cleanups_performed` (one cleanup per failed merge); its segments stay as they were.
    The reading is complete only with per index HTTP 200, a shard header with `failed` 0 and `successful` equal to
    `total` (a partial response leaves shards out of the sums), and the counter present in the primaries; `_shards`
    is recorded per index. Status: pass on a complete reading without a failed merge; warn on a complete reading with
    failed merges (D-179: reported, never blocking); fail when the reading is incomplete or no index is given. G-21
    is not a blocking gate (gates.NON_BLOCKING), so none of these stops a round."""
    o = http or os_http(env)
    out, problems, failed = {}, [], []
    if not indices:
        problems.append("no index to check")
    for idx in indices:
        code, j = o.json("GET", "/%s/_stats/merge,segments?level=shards" % idx, timeout_s=120)
        j = j if isinstance(j, dict) else {}
        sh = j.get("_shards") if isinstance(j.get("_shards"), dict) else None
        ij = (j.get("indices") or {}).get(idx) or {}
        pri = ij.get("primaries")
        if code != 200 or not pri:
            problems.append("%s: merge stats not readable (HTTP %s)" % (idx, code))
            out[idx] = {"http": code, "shards": sh}
            continue
        m, s = pri.get("merges") or {}, pri.get("segments") or {}
        rec = {"merges_total": m.get("total"), "merge_time_ms": m.get("total_time_in_millis"),
               "failed_merge_cleanups": m.get("unreferenced_file_cleanups_performed"),
               "segments": s.get("count"), "shards": sh}
        per = primary_shard_segments(ij.get("shards"))
        if per is not None:
            rec["segments_per_shard"] = per
        out[idx] = rec
        if sh is None or not isinstance(sh.get("total"), int) or sh.get("failed") != 0 or \
                sh.get("successful") != sh.get("total") or not sh.get("total"):
            problems.append("%s: incomplete shard response (_shards %s): the sums leave shards out" % (
                idx, json.dumps(sh, sort_keys=True) if sh is not None else "missing"))
        if rec["failed_merge_cleanups"] is None:
            problems.append("%s: merges.unreferenced_file_cleanups_performed missing from the primaries: failed merges "
                            "cannot be counted" % idx)
        elif rec["failed_merge_cleanups"] > 0:
            failed.append("%s: %s of %s merges failed (unreferenced_file_cleanups_performed), %s segments" % (
                idx, rec["failed_merge_cleanups"], rec["merges_total"], rec["segments"]))
    return {"gate": "G-21", "status": "fail" if problems else ("warn" if failed else "pass"),
            "detail": "; ".join(problems + failed), "indices": out}


def primary_shard_segments(shards) -> list | None:
    """The segment count of each primary shard, in shard order, from a `level=shards` stats response; None when the
    response has no shard section or a primary copy without a segment count."""
    if not isinstance(shards, dict) or not shards:
        return None
    out = []
    for k in sorted(shards, key=lambda x: int(x) if str(x).isdigit() else 0):
        pri = [c for c in shards[k] or [] if isinstance(c, dict) and (c.get("routing") or {}).get("primary")]
        if len(pri) != 1 or not isinstance((pri[0].get("segments") or {}).get("count"), int):
            return None
        out.append(pri[0]["segments"]["count"])
    return out


def mapping_check(env: dict, indices: dict, http=None) -> dict:
    """G-22: the live `_mapping` of each loaded index ({target: index}) against the rules of its schema file
    (obench.osmapping.check): every field of the type its rule gives, no field that no rule gives, the field count
    within `index.mapping.total_fields.limit`. The field list and types are recorded per index. Fails on any
    problem, on an unreadable mapping, and when no index is given. D-357 (obench.oscomposite): on an index of the
    composite data format the `store: true` the format adds to text fields is accepted; each index's accepted paths
    are kept (`composite_store`) and named in `accepted` and in the detail."""
    o = http or os_http(env)
    out, problems, accepted = {}, [], []
    if not indices:
        problems.append("no index to check")
    from .. import oscomposite, oslayout, osspans
    lg = oslayout.logs_name(env)
    pairs = []
    for target, idx in indices.items():
        if target == "logs" and lg and idx == lg:      # D-299: every index behind the daily logs alias
            pairs += [(target, m) for m in (oslayout.members(o, lg) or [idx])]
        else:
            pairs.append((target, idx))
    for target, idx in pairs:
        code, j = o.json("GET", "/%s/_mapping" % idx, timeout_s=120)
        live = ((j or {}).get(idx) or {}).get("mappings") if isinstance(j, dict) else None
        sc, sj = o.json("GET", "/%s/_settings?include_defaults=true&flat_settings=true" % idx, timeout_s=120)
        st = ((sj or {}).get(idx) or {}) if isinstance(sj, dict) else {}
        lim = (st.get("settings") or {}).get("index.mapping.total_fields.limit") or \
            (st.get("defaults") or {}).get("index.mapping.total_fields.limit")
        if code != 200 or not isinstance(live, dict):
            problems.append("%s: mapping not readable (HTTP %s)" % (idx, code))
            out[idx] = {"http": code}
            continue
        if target == "w2":                            # D-308: the W2 body of obench.w2schema
            from .. import w2schema
            want = w2schema.os_body(layout_=w2schema.layout(env))   # D-416
        elif target == "spans" and osspans.is_improved(env):            # D-320, D-377
            want = osspans.body(idx, osspans.of(env))
        elif target == "logs" and oslayout.is_chexact(env):             # D-367, D-375
            want = oslayout.chexact_body(idx, oslayout.of(env))
        else:
            want = oslayout.daily_index_body(env, lg) if (target == "logs" and lg) else osmapping.body(target, layout(env))
        r = oscomposite.check(want, live, int(lim) if lim else None, composite=oscomposite.is_composite(st))
        r["limit_source"] = "index settings" if lim else "default (not readable: HTTP %s)" % sc
        out[idx] = dict(r, target=target)
        problems += ["%s: %s" % (idx, x) for x in r["problems"][:20]]
        if r["composite_store"]:
            accepted.append(oscomposite.line(idx, r["composite_store"]))
    return {"gate": "G-22", "status": "fail" if problems else "pass",
            "detail": _g22_detail(problems, accepted), "indices": out, "accepted": accepted}


def _g22_detail(problems: list, accepted: list, cap: int = 2000) -> str:
    """G-22's detail: the problems (cut to fit), then every accepted difference in full (D-357)."""
    acc = "; ".join(accepted)
    pr = "; ".join(problems)[:max(0, cap - len(acc) - 2)] if acc else "; ".join(problems)[:cap]
    return "; ".join(x for x in (pr, acc) if x)


def preload_check(ds: dict, targets: list, env: dict | None = None) -> dict:
    """The pre-load check for the targets about to load: the dataset's attribute types against the bodies of its
    layout (D-164, obench.osmapping.types_check), then obench.loaders.layoutcheck. Raises RuntimeError on a type
    mismatch or an attribute key the index layout cannot hold."""
    from . import layoutcheck
    sigs = sorted(set(targets))
    if sigs == ["w2"]:      # D-308: the W2 table has no attribute maps; obgen w2-check checked its values
        return {"ok": True, "layout": "w2", "signals": {}}
    lay = layout(env or {}, ds.get("manifest"))
    tbad = [x for s in sigs for x in osmapping.types_check(ds.get("manifest"), s, lay)]
    if tbad:
        raise RuntimeError("pre-load check: the dataset's attribute_types differ from the %s index bodies: %s"
                           % (lay, "; ".join(tbad)[:800]))
    from .. import osspans
    bodies = {s: osmapping.body(s, lay) for s in sigs}
    if "spans" in bodies and osspans.is_improved(env or {}):            # D-320, D-377: the keys the Improved index holds
        bodies["spans"] = osspans.body(names(env)["os_spans"], osspans.of(env))
    res = layoutcheck.check(ds, sigs, bodies)
    bad = layoutcheck.failures(res)
    if bad:
        raise RuntimeError("pre-load check: attribute keys the index layout cannot hold: %s" % "; ".join(bad)[:800])
    return {"ok": True, "layout": lay, "signals": res}


def settings_check(env: dict, indices: dict, http=None) -> dict:
    """D-249: before a run queries OS-OPT indexes it did not load (`--reuse-load`, a resumed run, a unit rerun), each
    existing index ({target: index}) must have been created with the settings of the current schema body
    (index_body: the layout's file plus T1 creation settings). A sort, shard count or codec cannot change on an
    existing index, so an index created from another body must be loaded again. An absent index is recorded and is
    not a difference (the tests that read it fail on their own). -> {ok, indices: {index: {target, status, diff}}}."""
    from ..tuning import of as tuning_of
    o = http or os_http(env)
    skip = tuple((tuning_of(env, "os").get("after_load_settings") or {}).keys())
    out, ok = {}, True
    from .. import oslayout
    lg = oslayout.logs_name(env)
    for target, idx in sorted(indices.items()):
        if target == "logs" and lg and idx == lg:      # D-299: each day index, the write index, pipeline, template
            rec = oslayout.settings_check(env, o)
            if rec.get("status") == "absent":
                out[idx] = {"target": target, "status": "absent", "diff": []}
                continue
            for m, r in rec["indices"].items():
                out[m] = dict(r, target=target)
            for k, v in rec["objects"].items():
                out["%s (%s)" % (idx, k)] = {"target": target, "status": v, "diff": [] if v == "same" else [
                    {"setting": k, "want": "as in schemas/opensearch/daily/", "live": v}]}
                ok = ok and v == "same"
            ok = ok and rec["ok"]
            continue
        code, j = o.json("GET", "/%s/_settings?flat_settings=true" % idx, timeout_s=120)
        if code == 404:
            out[idx] = {"target": target, "status": "absent", "diff": []}
            continue
        live = ((j or {}).get(idx) or {}).get("settings") if isinstance(j, dict) else None
        if code != 200 or not isinstance(live, dict):
            out[idx] = {"target": target, "status": "unreadable (HTTP %s)" % code, "diff": []}
            ok = False
            continue
        from .. import caches, osspans
        d = caches.explain(settings_diff(index_body(env, target).get("settings") or {}, live, skip))
        from .. import loadoverride
        ovk = loadoverride.index_settings(env)
        for x in d:                     # D-446: a setting a rerun's override gave, named as such in the reason
            if x.get("setting") in ovk:
                x["from"] = "override"
        if target == "spans" and osspans.has_pipeline(env):            # D-320: its pipeline as the file gives it
            ps = osspans.pipeline_status(o, idx)
            if ps != "same":
                d.append({"setting": "pipeline " + osspans.pipeline_name(idx), "want": "as in schemas/opensearch/"
                          "improved/", "live": ps})
        if target == "logs" and oslayout.has_attr_pipeline(env):       # D-367: its pipeline as the file gives it
            ps = oslayout.chexact_pipeline_status(o, idx)
            if ps != "same":
                d.append({"setting": "pipeline " + oslayout.chexact_pipeline_name(idx), "want": "as in "
                          "schemas/opensearch/chexact/", "live": ps})
        if runs_no_pipeline(env, target):        # D-379, D-395: neither pipeline setting may name a pipeline
            for key in ("index.default_pipeline", "index.final_pipeline"):
                live_pipeline = live.get(key)
                if live_pipeline not in (None, "_none"):
                    d.append({"setting": key, "want": None, "live": live_pipeline})
        out[idx] = {"target": target, "status": "differs" if d else "same", "diff": d}
        ok = ok and not d
    return {"ok": ok, "indices": out}


def settings_problem(rec: dict) -> str | None:
    """The one-line reason of a failed settings_check, or None."""
    if rec.get("ok"):
        return None
    parts = []
    for idx, r in sorted((rec.get("indices") or {}).items()):
        if r["status"] == "differs":
            parts.append("%s: %s" % (idx, ", ".join("%s is %s, %s gives %s" % (
                x["setting"], json.dumps(x["live"]),
                "the rerun's load-setting override (D-446)" if x.get("from") == "override" else "the schema file",
                "no value (the default)" if x["want"] is None
                else json.dumps(x["want"])) for x in r["diff"][:4])))
        elif r["status"] in ("absent", "differs") and r.get("diff"):
            parts.append("%s: %s" % (idx, r["status"]))
        elif r["status"] != "same" and r["status"] != "absent":
            parts.append("%s: settings %s" % (idx, r["status"]))
    return ("a loaded OS-OPT index was not created from the current schema file (D-249); load the tier again "
            "(without --reuse-load): " + "; ".join(parts))[:1500]


class OsLoader:
    system = "os"

    def ensure_index(self, env: dict, target: str, *, recreate=False, layout_: str | None = None) -> dict:
        o = os_http(env)
        idx = names(env)[spec(target)[0]]
        from .. import oslayout
        if target == "logs" and oslayout.logs_name(env) == idx:
            return oslayout.ensure(o, env, idx, recreate=recreate)       # D-299: pipeline, template, write index
        code, _ = o.json("HEAD", f"/{idx}")
        if code == 200 and recreate:
            o.json("DELETE", f"/{idx}")
            code = 404
        if code == 200:
            return {"index": idx, "created": False}
        from .. import osspans
        if target == "spans" and osspans.has_pipeline(env):            # D-320: the pipeline before its index (none on improved-np, D-377)
            osspans.ensure_pipeline(o, idx)
        if target == "logs" and oslayout.has_attr_pipeline(env):       # D-367: the pipeline before its index (none on ch-exact-np, D-375)
            oslayout.ensure_chexact_pipeline(o, idx)
        code, j = o.json("PUT", f"/{idx}", index_body(env, target, layout_))
        if code >= 300:
            raise RuntimeError(f"create index {idx}: HTTP {code} {json.dumps(j)[:1500]}")
        # D-390: the effective settings of the new index, before any bulk: the service may drop or rewrite one;
        # D-396: they must be read (an index that does not answer yet is read again, CREATED_READS times)
        import time
        for k in range(CREATED_READS):
            chk = settings_check(env, {target: idx}, o)
            if (chk["indices"].get(idx) or {}).get("status") != "absent":
                break
            time.sleep(CREATED_READ_PAUSE_S)
        status = (chk["indices"].get(idx) or {}).get("status")
        if chk["ok"] and status != "same":
            raise RuntimeError("D-396: the settings of the new index %s could not be read (%s); no bulk is sent"
                               % (idx, status))
        if not chk["ok"]:
            raise RuntimeError("D-390: %s was created with other settings than its body; no bulk is sent: %s"
                               % (idx, settings_problem(chk)))
        from .. import loadoverride as _lo
        ovs = _lo.index_settings(env)
        return {"index": idx, "created": True, "settings_check": chk,
                **({"override_settings": ovs} if ovs else {})}         # D-448: the rerun's settings, read back above

    def place_shards(self, env: dict, dataset_manifest: dict, targets: list, indexes: list, ad: str):
        """D-274: create the round's indexes, check their shard placement before any bulk (obench.shardplace.check,
        raises when an index stays uneven) and start the load's placement sampler; -> the sampler (stop it after
        the load)."""
        from .. import shardplace
        lay = None if list(targets) == ["w2"] else layout(env, dataset_manifest)    # D-308: W2 has no W1 layout
        recs = [self.ensure_index(env, t, layout_=lay) for t in targets]
        from ..rundir import write_json
        write_json(os.path.join(ad, CREATED_FILE), recs)                            # D-390
        o = os_http(env)
        from .. import oslayout
        # D-299: the daily logs alias holds only its write index before the load (the day indices are created by the
        # template on their first row and read by G-23 at the timed pass); the sampler reads the alias, so every day
        # index is in its samples
        shardplace.check(o, oslayout.expand(env, indexes, o), ad)
        return shardplace.Sampler(o, indexes, ad).start()

    def load(self, env: dict, dataset_manifest: dict, target: str, files: list, out_dir: str) -> dict:
        key, shape, _ = spec(target)
        # D-164: the dataset's layout; D-308: a W2 file has one document shape, whatever the W1 layout of the run
        lay = "w2" if target == "w2" else layout(env, dataset_manifest)
        self.ensure_index(env, target, layout_=lay)
        idx = names(env)[key]
        o = os_http(env)
        procs = int(env.get("loader", {}).get("os_procs", 8))
        jobs = [(f, shape, idx, o.endpoint, env["region"], {"layout": lay, **getattr(o, "auth_opts", dict)()}) for f in files]
        t0 = time.monotonic()
        with get_context("spawn").Pool(min(procs, max(1, len(jobs)))) as pool:
            res = pool.map(_bulk_file, jobs, chunksize=1)
        wall = time.monotonic() - t0
        t_ack = time.time()
        from ..tuning import os_after_load
        os_after_load(env, idx, o)
        from ..drivers.ingest import queryable
        sig = shape
        whole = len(files) == sum(1 for f in (dataset_manifest or {}).get("files", []) if f.get("signal") == sig)
        q = (queryable(env, "os", {"manifest": dataset_manifest}, {target: t_ack}).get(target) or {}) if whole else {}
        rc, rj = o.json("POST", f"/{idx}/_refresh", timeout_s=600)   # after the natural refresh was measured
        tot = {k: sum(r.get(k, 0) for r in res) for k in ("docs", "bulks", "retries_429", "other_retries",
                                                            "item_retries_429", "item_errors",
                                                            "item_retries_transient", "items_unresolved",
                                                            "bulks_resent_502", "bulks_resent_no_response",
                                                            "retry_s")}
        tot["item_resent"] = {}
        for r in res:
            for k, v in (r.get("item_resent") or {}).items():
                tot["item_resent"][k] = tot["item_resent"].get(k, 0) + v
        tot["item_failures"] = {}
        for r in res:
            for k, v in (r.get("item_failures") or {}).items():
                tot["item_failures"][k] = tot["item_failures"].get(k, 0) + v
        tot["item_failure_reason"] = next((r["item_failure_reason"] for r in res if r.get("item_failure_reason")),
                                          None)
        tot["ambiguous"] = sum(len(r.get("ambiguous") or []) for r in res)
        unm = {}
        for r in res:
            for k, v in (r.get("unmapped") or {}).items():
                unm[k] = unm.get(k, 0) + v
        out = {"system": "os", "target": target, "index": idx, "files": len(files), "procs": procs, "totals": tot,
               "last_ack_wall": t_ack, **q,
               "bulk_bytes_max": max([r["bulk_bytes_max"] for r in res] or [0]), "wall_s": round(wall, 3),
               "refresh": {"status": rc, "shards": rj.get("_shards") if isinstance(rj, dict) else None},
               "unmapped": unm, "per_file": res}
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        Path(out_dir, f"load-os-{target}.json").write_text(json.dumps(out, indent=1))
        if unm:
            # D-142: every system must hold the same values; a value the index cannot take as it is fails the load
            out["error"] = "unmapped attribute values: %s" % json.dumps(dict(sorted(unm.items())))[:600]
        return out

    def row_check(self, env: dict, target: str, expected: dict | None = None) -> dict:
        """The G-03 reading of one index (obench.rowcheck)."""
        from ..rowcheck import read_os
        return read_os(env, names(env)[spec(target)[0]], target)

    def drop(self, env: dict, target: str) -> dict:
        idx = names(env)[spec(target)[0]]
        from .. import oslayout
        if target == "logs" and oslayout.logs_name(env) == idx:
            return {"index": idx, "status": 200, "daily": oslayout.drop(os_http(env), idx)}
        code, j = os_http(env).json("DELETE", f"/{idx}")
        from .. import osspans
        if target == "spans" and osspans.has_pipeline(env):            # D-320
            return {"index": idx, "status": code, "pipeline": osspans.drop_pipeline(os_http(env), idx)}
        if target == "logs" and oslayout.has_attr_pipeline(env):       # D-367
            return {"index": idx, "status": code, "pipeline": oslayout.drop_chexact_pipeline(os_http(env), idx)}
        return {"index": idx, "status": code}
