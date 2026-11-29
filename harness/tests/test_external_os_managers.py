# SPDX-License-Identifier: Apache-2.0
"""An external OpenSearch target file with dedicated cluster managers: what the env records from its declared lines."""
import json

from obench.env import external_os


def test_the_declared_dedicated_managers_reach_the_env(tmp_path):
    """The target file's declared lines as the owner gave them: the env records 3 dedicated cluster managers, the
    pins' label and how the AZ ID was chosen (placeholder endpoint)."""
    p = tmp_path / "ext.json"
    p.write_text(json.dumps({"endpoint": "https://search-bench-dom-abcdefghijklmnopqrstuvwxyz.eu-west-1.es.amazonaws.com",
                             "auth": "basic", "basic_auth_file": "/home/ubuntu/.obench/os-basic-auth.json",
                             "declared": {"data_nodes": "3 x or2.4xlarge.search",
                                          "masters": "3 x m7g.large.search dedicated cluster managers"},
                             "version_pin": "3.9.0", "label": "OS 3.9 (external, dedicated managers)",
                             "az_choice": "the probe's pick"}))
    o = external_os(str(p))
    assert o["masters"] == {"count": 3, "instance_type": "m7g.large.search"}
    assert (o["count"], o["instance_type"], o["az_choice"]) == (3, "or2.4xlarge.search", "the probe's pick")
