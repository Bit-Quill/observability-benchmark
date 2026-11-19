# SPDX-License-Identifier: Apache-2.0
"""Raw responses of the answer units (D-130).

The answer units (TC-VAL-01, TC-VAL-02) keep the body of every OS-OPT and ClickHouse answer as the engine sent it,
next to the parsed answers (answers-os.jsonl, answers-ch.jsonl): raw-os.jsonl.gz and raw-ch.jsonl.gz in the attempt
folder, one JSON object per answer. The OpenSearch SQL variant of a query (TC-VAL-01, reported, not scored) goes to
raw-os-sql.jsonl.gz, and each os_variants index (D-100, e.g. qlogs_tpl) to raw-<variant>-os.jsonl.gz and
raw-<variant>-ch.jsonl.gz, so each body keeps the verdict of its own entry:

  qid, literal_set, literal_key   the answer (the same keys as answers-*.jsonl)
  variant                         the os_variants index, for those files only
  status, http_status             the execution status and the HTTP status
  bytes, sha256                   size and SHA-256 of the whole body
  kept, truncated                 bytes stored: the whole body, or its first CAP bytes when it is larger
  encoding, body                  "utf-8": the stored bytes as text; "base64": bytes that are not UTF-8 (kept in the
                                  archive only: a report shows their size and hash, never the encoded bytes)

Parsing drops what the rows do not carry: the PPL `total`, `size`, `status` and `schema` types, the ClickHouse
`meta` types and `statistics` block (server elapsed time, rows and bytes read), and how each value is written. The
body keeps them. A backend returns a body only when its execute() is called with raw=True; only the answer units ask,
and they are not timed, so no latency changes.
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os

CAP = 1 << 20          # bytes stored per body (1 MiB)
SIDES = ("os", "ch")
SQL_SIDE = "os_sql"    # the OpenSearch SQL variant of a query, beside its PPL answer


def file_name(side: str, variant: str | None = None, schema: str = "ch") -> str:
    """raw-os.jsonl.gz, raw-ch.jsonl.gz; raw-os-sql.jsonl.gz for the SQL variant; raw-<variant>-<side>.jsonl.gz for
    an os_variants index; raw-ch-cs.jsonl.gz for the ClickHouse side of the ClickStack schema (schema cs)."""
    cs = "-cs" if schema == "cs" and side == "ch" else ""
    return "raw-%s%s%s.jsonl.gz" % ("%s-" % variant if variant else "", "os-sql" if side == SQL_SIDE else side, cs)


def _text(b: bytes, cut: bool) -> tuple:
    """(encoding, text, bytes used). A body cut at CAP may end inside a UTF-8 character: only the bytes of that last,
    incomplete character are dropped. Any other byte that is not UTF-8 makes the whole stored prefix base64."""
    try:
        return "utf-8", b.decode("utf-8"), len(b)
    except UnicodeDecodeError as e:
        # the first error is the one reported, so everything before e.start decodes
        if cut and e.reason == "unexpected end of data" and e.start >= len(b) - 3:
            return "utf-8", b[:e.start].decode("utf-8"), e.start
    return "base64", base64.b64encode(b).decode("ascii"), len(b)


def line(qid: str, literal_set: int, literal_key: str, side: dict, body: bytes | None, cap: int = CAP,
         variant: str | None = None) -> dict | None:
    """The record of one answer; side is the validation entry's side ({"status", "http_status", ...}). None when the
    backend returned no body (it was not asked to)."""
    if body is None:
        return None
    enc, txt, used = _text(body[:cap], len(body) > cap)
    rec = {"qid": qid, "literal_set": literal_set, "literal_key": literal_key, "status": (side or {}).get("status"),
           "http_status": (side or {}).get("http_status"), "bytes": len(body),
           "sha256": hashlib.sha256(body).hexdigest(), "kept": used, "truncated": used < len(body),
           "encoding": enc, "body": txt}
    if variant:
        rec["variant"] = variant
    return rec


def append(path: str, rec: dict) -> None:
    """One record appended as its own gzip member, so the lines written before a failure stay readable."""
    with gzip.open(path, "at", encoding="utf-8") as f:
        f.write(json.dumps(rec, separators=(",", ":")) + "\n")


def load(ad: str, side: str, preview: int | None = None, variant: str | None = None, schema: str = "ch") -> dict:
    """{(qid, literal_key): record} of one attempt folder ({} when it kept no bodies, e.g. a run before D-130). With
    preview, each body is cut to that many characters and preview_cut says whether it was."""
    out = {}
    p = os.path.join(ad, file_name(side, variant, schema))
    if not os.path.exists(p):
        return out
    try:
        with gzip.open(p, "rt", encoding="utf-8") as f:
            for ln in f:
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                if preview is not None:
                    b = r.get("body") or ""
                    r["preview_cut"] = len(b) > preview
                    r["body"] = b[:preview]
                out[(r.get("qid"), r.get("literal_key"))] = r
    except (OSError, EOFError):   # a file cut short (the unit stopped while writing): the lines read are kept
        pass
    return out
