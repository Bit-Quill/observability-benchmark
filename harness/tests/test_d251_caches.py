# SPDX-License-Identifier: Apache-2.0
"""D-251: the OS-OPT indexes keep their caches at the engine defaults (the published template sets neither); an index
created with them off is not reused (D-249)."""
import json
from pathlib import Path

from obench.loaders import os_bulk

REPO = Path(__file__).resolve().parents[2]
CACHES = ("index.queries.cache.enabled", "index.requests.cache.enable")


def test_neither_index_body_sets_a_cache():
    for f in ("obench-logs-index.json", "obench-spans-index.json"):
        st = json.loads((REPO / "schemas" / "opensearch" / f).read_text())["settings"]
        assert not [k for k in st if k in CACHES or "cache" in k], f


def test_an_index_created_with_the_caches_off_differs():
    body = os_bulk.index_body({}, "spans", layout_="typed")["settings"]
    live = {k: (v if isinstance(v, list) else str(v).lower() if isinstance(v, bool) else str(v)) for k, v in body.items()}
    assert os_bulk.settings_diff(body, live) == []
    live.update({"index.queries.cache.enabled": "false", "index.requests.cache.enable": "false"})
    d = os_bulk.settings_diff(body, live)
    assert sorted(x["setting"] for x in d) == sorted(CACHES) and all(x["want"] is None for x in d)
