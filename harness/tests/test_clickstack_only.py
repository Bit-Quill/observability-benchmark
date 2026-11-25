# SPDX-License-Identifier: Apache-2.0
"""D-158: ClickHouse runs the ClickStack schema only. New plans list OS-OPT and ClickStack; the reports of such a run
have one comparison in the primary report directory; runs recorded with the exporter schema keep both comparisons;
the ClickStack texts that run are the overlay's, rebuilt deterministically from the catalog."""
import glob
import os
import sys
from pathlib import Path

import pytest

from obench import catalog, plan, systems
from obench.loaders.ch_insert import ChLoader
from obench.report import model

REPO = Path(__file__).resolve().parents[2]


def test_new_runs_name_os_and_clickstack():
    assert systems.CURRENT == ("os", "cs") and systems.NAME["cs"] == "ClickHouse (ClickStack)"
    assert ChLoader().system == "cs"
    assert "ch" in systems.SYSTEMS                     # archived runs and plans recorded with it still load


def test_no_plan_runs_the_exporter_schema():
    from obench.cli import executor_types
    cats = {}
    for p in sorted(glob.glob(str(REPO / "plans" / "*.yaml"))):
        if os.path.basename(p).startswith("T1-candidates"):
            continue
        wl = plan.workload_of(p)            # D-308: a W2 plan loads with the W2 catalog
        pl = plan.load(p, cats.setdefault(wl, catalog.load_for(wl)), executor_types())
        assert "ch" not in pl.systems, p
        assert not [t.id for t in pl.tests if "ch" in t.systems], p


def test_comparisons_and_report_dirs():
    assert model.comparisons(False, True) == [("cs", False)]
    assert model.comparisons(True, True) == [("ch", True), ("cs", True)]
    assert model.comparisons(True, False) == [("ch", True)]
    with model.ch_schema("cs", both=False):
        assert model.report_dir("/r/report") == "/r/report" and model.single()
    with model.ch_schema("cs"):
        assert model.report_dir("/r/report") == "/r/report-clickstack" and not model.single()
    with model.ch_schema("ch"):
        assert model.report_dir("/r/report") == "/r/report"


def test_clickstack_overlay_is_current():
    sys.path.insert(0, str(REPO / "tools"))
    import clickstack_overlay
    with open(REPO / "queries" / "catalog" / "clickstack.yaml", encoding="utf-8") as f:
        assert f.read() == clickstack_overlay.render()


def test_every_catalog_query_has_its_clickstack_text():
    cat = catalog.load()
    missing = [q for q in cat.ids() if cat.get(q).text("ch", "chsql") and not cat.get(q).text("cs", "chsql")]
    assert not missing


def test_g17_reads_the_clickstack_tables(monkeypatch, tmp_path):
    from obench.qualify import invariants
    seen = []

    class H:
        def __init__(self, env):
            pass

        def query(self, sql, **k):
            seen.append(sql)
            return {"rows": [[0, 1]]}
    import obench.backends.chhttp as chh
    monkeypatch.setattr(chh, "ChHttp", H)
    invariants.run({"targets": {"os_logs": "a", "os_spans": "b", "clickhouse_database": "db"}}, str(tmp_path))
    assert seen and all("db_cs." in s for s in seen if " FROM db" in s)
    assert any("db_cs.otel_traces" in s for s in seen) and not any("otel_spans" in s for s in seen)


def test_sweep_loads_clickstack():
    from obench import sweep
    assert sweep.LOADS == {"os": "os", "ch": "cs"}


@pytest.mark.parametrize("name", ["otel_logs.sql", "otel_spans.sql"])
def test_exporter_files_stay_for_archived_runs(name):
    assert (REPO / "schemas" / "clickhouse" / "exporter" / name).exists()
