# SPDX-License-Identifier: Apache-2.0
"""D-317: the cache block of both report views ("Systems, hardware and data" in the full view, the setup summary in
the concise view): the OS-OPT index caches per layout and per index, as read live with their source, and the
ClickHouse query-level and server caches, as read live (obench.caches, caches.json). A run without caches.json (before
D-317) has no block, so its reports do not change."""
from __future__ import annotations

import json
import os
from html import escape

from .html import table

POLICY = ("Both OpenSearch index caches (index.queries.cache.enabled, the node query cache; "
          "index.requests.cache.enable, the shard request cache) are left at the engine defaults, on, in both logs "
          "layouts and on the spans index (D-251, D-317). The spans index is one index that both layouts read, so its "
          "cache state is the same for both. ClickHouse's caches are its defaults; the values below are read live.")


def run_record(run_path: str) -> dict | None:
    try:
        with open(os.path.join(run_path, "caches.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _cell(r):
    if not r or r.get("value") is None:
        return "not read"
    return "<b>%s</b> (%s)" % (escape(str(r["value"])), escape(str(r.get("source"))))


def html(recs: dict, concise: bool = False) -> str:
    """The block for {run id: caches.json record}; "" when no run has one."""
    recs = {k: v for k, v in (recs or {}).items() if v}
    if not recs:
        return ""
    out = ['<p class="note"><b>Caches.</b> %s</p>' % escape(POLICY)]
    for rid, r in sorted(recs.items()):
        head = "<h4>%s</h4>" % escape(rid) if len(recs) > 1 else ""
        rows = []
        for ix, d in sorted((r.get("os") or {}).items(), key=lambda x: (x[1].get("kind", ""), x[0])):
            if d.get("readable") is False:
                rows.append(["<code>%s</code>" % escape(ix), escape(d.get("kind", "")), "not readable (HTTP %s)" %
                             escape(str(d.get("http"))), ""])
                continue
            rows.append(["<code>%s</code>" % escape(ix), escape(d.get("kind", "")),
                         _cell(d.get("index.queries.cache.enabled")), _cell(d.get("index.requests.cache.enable"))])
        out.append(head + ("<p class=\"note\">OpenSearch, read live at %s (before %s).</p>" % (
            escape(str(r.get("at"))), escape(str(r.get("before_step")))) if not concise else ""))
        if rows:
            out.append('<div style="overflow-x:auto">%s</div>' % table(
                ["index", "layout / kind", "index.queries.cache.enabled", "index.requests.cache.enable"], rows))
        if r.get("os_error"):
            out.append('<p class="note bad">OpenSearch caches not read: %s</p>' % escape(r["os_error"]))
        ch = r.get("ch") or {}
        crow = []
        for key, label in (("settings", "system.settings"), ("server_settings", "system.server_settings")):
            for n, v in sorted((ch.get(key) or {}).items()):
                crow.append([escape(label), "<code>%s</code>" % escape(n), escape(str(v.get("value"))),
                             "changed" if v.get("changed") else "default"])
        if crow:
            out.append('<div style="overflow-x:auto">%s</div>' % table(
                ["ClickHouse table", "setting", "value", "changed from the default"], crow))
        if r.get("ch_error"):
            out.append('<p class="note bad">ClickHouse caches not read: %s</p>' % escape(r["ch_error"]))
    return "".join(out)
