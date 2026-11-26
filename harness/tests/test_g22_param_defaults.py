# SPDX-License-Identifier: Apache-2.0
"""G-22 (obench.oscomposite.check, which obench.loaders.prebuilt.code_hash() does not read) on a schema file that
spells out a parameter at its default: `_mapping` leaves `"index": true` out, so the live field has no `index` key,
and the check compares the file's value with the default. Without that, the ch-exact logs index (D-367, `severity.text`
with `"index": true`) failed G-22 after every load as "severity.text: index is None live, True in its rule"."""
from __future__ import annotations

import copy
import json
from pathlib import Path

from obench import oscomposite

CHEXACT = Path(__file__).resolve().parents[2] / "schemas" / "opensearch" / "chexact" / "obench-logs-chexact-index.json"


def _drop(props: dict, key: str, value) -> dict:
    """The properties as `_mapping` returns them: `key` left out wherever it holds `value`."""
    out = {}
    for name, node in props.items():
        node = dict(node)
        if node.get(key) == value:
            node.pop(key)
        if "properties" in node:
            node["properties"] = _drop(node["properties"], key, value)
        out[name] = node
    return out


def _body() -> dict:
    return json.loads(CHEXACT.read_text())


def _severity(props: dict) -> dict:
    return props["severity"]["properties"]["text"]


def test_the_ch_exact_file_spells_out_index_true_on_severity_text():
    assert _severity(_body()["mappings"]["properties"])["index"] is True


def test_index_true_in_the_file_matches_a_live_field_without_index():
    b = _body()
    live = copy.deepcopy(b["mappings"])
    live["properties"] = _drop(live["properties"], "index", True)
    assert "index" not in _severity(live["properties"])
    r = oscomposite.check(b, live, composite=True)
    assert not [p for p in r["problems"] if ": index is " in p], r["problems"]


def test_index_false_live_still_fails_a_file_that_says_true():
    b = _body()
    live = copy.deepcopy(b["mappings"])
    _severity(live["properties"])["index"] = False
    r = oscomposite.check(b, live, composite=True)
    assert "severity.text: index is False live, True in its rule" in r["problems"]


def test_index_false_in_the_file_fails_a_live_field_at_the_default():
    b = _body()
    _severity(b["mappings"]["properties"])["index"] = False
    live = copy.deepcopy(b["mappings"])
    _severity(live["properties"]).pop("index")
    r = oscomposite.check(b, live, composite=True)
    assert "severity.text: index is True live, False in its rule" in r["problems"]
