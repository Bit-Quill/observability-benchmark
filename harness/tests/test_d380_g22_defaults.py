# SPDX-License-Identifier: Apache-2.0
"""D-380: G-22 fails a live `index: false` or `doc_values: false` on a field whose rule leaves the parameter at its
default (true); an omitted default, or an explicit true, still passes."""
import copy

import pytest

from obench import oscomposite, oslayout, osspans, w2schema


def _leaf(mappings, path):
    node = mappings["properties"]
    parts = path.split(".")
    # the bodies nest objects by their first segment and keep dotted keys below (resource.attributes.service.name)
    for i in range(len(parts)):
        head = ".".join(parts[:i + 1])
        if head in node:
            rest = ".".join(parts[i + 1:])
            if not rest:
                return node[head]
            node = node[head]["properties"]
            return _leaf({"properties": node}, rest) if rest not in node else node[rest]
    raise KeyError(path)


CASES = [
    # D-404: service.name and http.route are index: false in the np files, so the cases use trace ids
    ("logs ch-exact-np", lambda: oslayout.chexact_body("obench-logs-r1", "ch-exact-np"), "traceId", "index"),
    ("spans improved-np", lambda: osspans.body("obench-spans-i1", "improved-np"), "trace_id", "index"),
    ("w2", w2schema.os_body, "client_ip", "doc_values"),
    ("w2", w2schema.os_body, "pod_ip", "doc_values"),
]


@pytest.mark.parametrize("name,body,path,param", CASES)
def test_a_changed_default_fails(name, body, path, param):
    b = body()
    assert param not in _leaf(b["mappings"], path)                  # the rule leaves the default
    live = copy.deepcopy(b["mappings"])
    _leaf(live, path)[param] = False
    r = oscomposite.check(b, live, composite=True)
    assert not r["ok"] and "%s: %s is False live, its rule leaves the default (true)" % (path, param) in r["problems"]


@pytest.mark.parametrize("name,body,path,param", CASES)
def test_an_omitted_or_explicit_default_passes(name, body, path, param):
    b = body()
    assert oscomposite.check(b, copy.deepcopy(b["mappings"]), composite=True)["ok"]
    live = copy.deepcopy(b["mappings"])
    _leaf(live, path)[param] = True
    assert oscomposite.check(b, live, composite=True)["ok"]


def test_a_rule_that_sets_the_parameter_is_compared_as_before():
    b = oslayout.chexact_body("obench-logs-r1", "ch-exact-np")
    live = copy.deepcopy(b["mappings"])
    _leaf(live, "attributes.session.id")["index"] = True           # the rule says false
    r = oscomposite.check(b, live, composite=True)
    assert not r["ok"] and any(p.startswith("attributes.session.id: index is True live") for p in r["problems"])
    assert oscomposite.DEFAULT_TRUE == ("index", "doc_values")
