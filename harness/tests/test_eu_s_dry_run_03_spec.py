# SPDX-License-Identifier: Apache-2.0
"""campaigns/eu-s-dry-run-03.yaml: one P0 S round on a second external OpenSearch 3.9 domain (3 data nodes and 3
dedicated cluster managers) and ClickStack in eu-west-1, on stack EA1 in euw1-az3 (the AZ probe's pick), at the
dataset, frozen loader setting and pins of campaigns/eu-s-dry-run-02.yaml, with one merged report (D-188)."""
import json
from pathlib import Path

import yaml

from obench.campaign import campreport
from obench.campaign.spec import load_spec
from obench.env import RUN_RX, external_os

ROOT = Path(__file__).resolve().parents[2]


def test_eu_s_dry_run_03_is_one_s_round_on_the_second_external_domain_in_euw1_az3():
    s = load_spec(str(ROOT / "campaigns" / "eu-s-dry-run-03.yaml"))
    ref = yaml.safe_load(open(ROOT / "campaigns" / "eu-s-dry-run-02.yaml"))
    assert s.doc["name"] == "eu-s-dry-run-03"
    for k in ("topology", "region", "dataset", "frozen", "estimate_h"):
        assert s.doc[k] == ref[k], k
    want = dict(ref["pins"], az_id="euw1-az3", os_label="OS 3.9 (external, dedicated managers)")
    assert {k: v for k, v in s.doc["pins"].items() if k != "az_choice"} == want
    assert s.doc["pins"]["os_label"] != ref["pins"]["os_label"]                  # the two domains stay apart
    assert s.doc["pins"]["az_choice"].startswith("the probe's pick")
    assert s.doc["placements"] == {"euw1-az3": ["EA1"]}
    [j] = s.jobs
    assert (j.id, j.kind, j.stack, j.round, j.plan) == ("eu-s-dry-run-03-a", "round", "EA1", 1, "plans/p0-S.yaml")
    assert not j.teardown and not j.needs and j.loader_from == ["sweep"] and j.params["tiers"] == ["S"]
    assert campreport.groups(type("E", (), {"spec": s})()) == [None]        # one merged report
    run_id = "%s-%s" % ("p0eu3ea1", j.id)
    assert RUN_RX.match("p0eu3ea1") and len(run_id) == 26 <= 36              # the conductor run id is not cut
    text = (ROOT / "campaigns" / "eu-s-dry-run-03.yaml").read_text()
    assert "m7g.large.search" in text and "dedicated cluster managers" in text and "NOT the domain" in text
    assert "euw1-az3     1.43 / 2.29" in text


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
