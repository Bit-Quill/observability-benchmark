# SPDX-License-Identifier: Apache-2.0
"""The external OpenSearch topology (D-171): headline-v2 with the domain declared, not deployed."""
from obench.env import load_topologies


def test_the_external_topology_is_headline_v2_without_a_domain():
    t = load_topologies()
    x, v2 = t["headline-v2-extos"], t["headline-v2"]
    assert x["os"]["external"] is True and "external" not in v2["os"]
    assert {k: x["os"][k] for k in ("instance_type", "count", "masters", "ebs", "replicas")} == \
        {k: v2["os"][k] for k in ("instance_type", "count", "masters", "ebs", "replicas")}   # the declared shape
    for k in ("ch", "clients", "loader"):
        assert x[k] == v2[k], k
