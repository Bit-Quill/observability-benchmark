# SPDX-License-Identifier: Apache-2.0
"""D-400: the environment report compares a W2 run's W2 index with the body TC-ING-01 sent (w2schema.os_body with the
run's cache policy)."""
import copy
import json
from pathlib import Path

from obench import caches, w2schema
from obench.report import envinfo
from obench.report.envinfo import template_diff

REPO = Path(__file__).resolve().parents[2]
OFF = {"create_settings": caches.create_settings({"os_index_caches": "off"})}


def _live():
    b = w2schema.os_body()
    b["settings"].update(OFF["create_settings"])
    return {"settings": copy.deepcopy(b["settings"]), "mapping": copy.deepcopy(b["mappings"])}


def test_a_matching_capture_shows_its_file_and_no_difference():
    td = template_diff("obench-w2-r1", _live(), str(REPO), None, None, None, None, OFF)
    assert td["template"] == "w2/obench-w2-index.json"
    assert not td["settings_changed"] and not td["mapping_diff"] and "other_version" not in td


def test_a_changed_compression_shows_the_difference():
    live = _live()
    live["settings"]["index.parquet.compression_type"] = "LZ4"
    td = template_diff("obench-w2-r1", live, str(REPO), None, None, None, None, OFF)
    assert td["settings_changed"]["parquet.compression_type"] == ("ZSTD", "LZ4")


def test_another_recorded_file_version_is_named():
    lock = {"schema_files": {"opensearch/w2/obench-w2-index.json": "0" * 64}}
    td = template_diff("obench-w2-r1", _live(), str(REPO), None, lock, None, None, OFF)
    assert td["other_version"] == "0" * 64


def test_os_live_records_the_w2_cache_policy(tmp_path):
    a = tmp_path / "r1-TC-ING-01-os" / "a1"
    a.mkdir(parents=True)
    (a / "os-indices.json").write_text(json.dumps({"indices": {}}))
    (tmp_path / "env.json").write_text(json.dumps({"workload": "w2", "os_index_caches": "off"}))
    assert envinfo.os_live(str(tmp_path))["w2"] == OFF


def test_a_w1_run_is_unchanged():
    td = template_diff("obench-spans-r1", {"settings": {}, "mapping": {}}, str(REPO), "typed")
    assert td["template"] == "obench-spans-index.json"
