# SPDX-License-Identifier: Apache-2.0
"""D-123: tier volumes XS 10M, S 100M, M 1B rows per signal; XS and S under datasets/v4 (datasets/v5 since D-164), M
under datasets/v3 (datasets/v5 since D-167 for the new specs); a spec
whose new tiers are not built yet carries `unbuilt` pins, which deploy/oneclick.py refuses before it creates anything."""
import importlib.util
import json
import sys
from dataclasses import asdict
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
NEW_SPECS = ("smoke-v1", "quick-v1", "quick-fresh", "p0-quick", "p0-xs-v2", "p0-s-v2", "p0-m-v2",
             "xs-dry-run-01", "s-dry-run-01", "s-dry-run-02", "m-dry-run-01",
             "m-dry-run-02", "s-dry-run-03", "eu-xs-dry-run-01", "m-dry-run-03",
             "eu-xs-dry-run-02", "s-dry-run-04", "eu-xs-dry-run-03", "eu-s-dry-run-01", "eu-s-dry-run-02",
             "eu-m-dry-run-01", "eu-s-dry-run-03")


@pytest.fixture(scope="module")
def oc():
    pytest.importorskip("boto3")
    spec = importlib.util.spec_from_file_location("oneclick", ROOT / "deploy" / "oneclick.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["oneclick"] = m
    spec.loader.exec_module(m)
    return m


def _ds(name):
    return yaml.safe_load(open(ROOT / "campaigns" / (name + ".yaml")))["dataset"]



def _sha(p):
    import hashlib
    return hashlib.sha256(open(p, "rb").read()).hexdigest()


def test_tier_volumes():
    pytest.importorskip("pyarrow")
    sys.path.insert(0, str(ROOT / "generator"))
    from obgen.gen import TIERS
    assert {t: (TIERS[t].logs, TIERS[t].spans) for t in ("XS", "S", "M")} == {
        "XS": (10_000_000, 10_000_000), "S": (100_000_000, 100_000_000), "M": (1_000_000_000, 1_000_000_000)}
    # the G-15 sample keeps the v3 XS definition (name included), so its pinned manifest is unchanged
    old_xs = json.load(open(ROOT / "samples" / "xs" / "manifest.json"))["tier"]
    assert asdict(TIERS["XS-sortbug-repro"]) == old_xs and old_xs["name"] == "XS"
    # M's volumes are unchanged: the v3 data stays valid for the finished campaigns, and v5 M (D-167) has the same tier
    assert asdict(TIERS["M"]) == json.load(open(ROOT / "samples" / "M.manifest.json"))["tier"]
    assert asdict(TIERS["M"]) == json.load(open(ROOT / "samples" / "v5" / "M.manifest.json"))["tier"]


@pytest.mark.parametrize("name", NEW_SPECS)
def test_new_campaigns_read_the_new_tiers(oc, name):
    ds = _ds(name)
    ver = {}
    for t, p in ds["tiers"].items():
        # D-123: XS and S under datasets/v4 (seed v3); D-164: under datasets/v5 (seed v4, typed attributes); D-167: M
        # under datasets/v5 too
        assert p in ("datasets/v4/%s/42" % t, "datasets/v5/%s/42" % t) if t != "M" else p == "datasets/v5/M/42"
        ver[t] = p.split("/")[1]
    # one index layout per run (D-164): a spec does not mix v5 tiers with older ones
    assert len({v == "v5" for v in ver.values()}) == 1, ver
    # a tier built since D-123 has its manifest committed under samples/<version> and pinned; the others stay
    # `unbuilt`
    built = {t for t in ds["tiers"] if (ROOT / "samples" / ver[t] / ("%s.manifest.json" % t)).exists()}
    for t in built:
        assert ds["pins"][t] == _sha(ROOT / "samples" / ver[t] / ("%s.manifest.json" % t))
    assert sorted(oc.unbuilt_pins(ds)) == sorted("dataset.pins.%s" % t for t in ds["tiers"]
                                                 if t != "M" and t not in built)
    # COMPAT reads the 100k-row G-15 sample, not the 10M-row tier XS
    assert (ds.get("samples") or {}).get("XS-sortbug-repro", {}).get("prefix") == "samples/v3/XS-sortbug-repro"


def test_finished_campaign_specs_keep_their_v3_pins(oc):
    for name in ("p0-sm-v1", "headline-v1", "full-m-v1", "full-s-v1"):
        ds = _ds(name)
        assert all(p.startswith("datasets/v3/") for p in ds["tiers"].values())
        assert oc.unbuilt_pins(ds) == []


def test_unbuilt_pins_cover_prebuilt_and_samples(oc):
    ds = {"tier": "S", "tiers": {"S": "x"}, "pins": {"S": "a" * 64},
          "prebuilt": {"M": {"prefix": "p", "manifest_sha256": "unbuilt"}},
          "samples": {"r": {"prefix": "q", "manifest_sha256": "b" * 64}}}
    assert oc.unbuilt_pins(ds) == ["dataset.prebuilt.M"]
    assert oc.unbuilt_pins({"tier": "S", "tiers": {"S": "x", "XS": "y"}, "manifest_sha256": "unbuilt"}) == \
        ["dataset.pins.S"]                    # XS has no pin at all: copied without one, as before


def _unbuilt_quick(tmp_path):
    """campaigns/p0-quick.yaml with its tier XS pin not built yet (every committed spec is built now)."""
    import re
    s = (ROOT / "campaigns" / "p0-quick.yaml").read_text()
    s = re.sub(r"(?m)^(    XS: )[0-9a-f]{64}$", r"\1unbuilt", s)
    p = tmp_path / "p0-quick-unbuilt.yaml"
    p.write_text(s)
    return str(p)


def test_up_refuses_an_unbuilt_spec_before_anything_else(oc, monkeypatch, tmp_path):
    e = oc.Env.__new__(oc.Env)
    e.a = type("A", (), {"spec": _unbuilt_quick(tmp_path), "ssh_cidr": ["192.0.2.0/24"], "dataset_root": None})()
    monkeypatch.setattr(e, "preflight", lambda *a: pytest.fail("preflight ran"), raising=False)
    with pytest.raises(SystemExit, match=r"dataset.pins.XS.* not built yet"):
        e.up()


def test_quick_plan_reads_the_sample_and_scales_the_load_budgets():
    text = (ROOT / "plans" / "quick.yaml").read_text()
    assert "g15_dataset: samples/v3/XS-sortbug-repro" in text and "datasets/v3/XS" not in text
    assert "budget_s: {XS: 450, S: 4500}" in text and "budget_s: 4550, quick_tiers: [XS]" in text
