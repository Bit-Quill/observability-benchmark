# SPDX-License-Identifier: Apache-2.0
"""purge_v2: refused targets and paths, the host-disk purge after a dry run, occurrence classes (python -m pytest
tools/regen)."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import purge_v2 as pv  # noqa: E402

N = "4" * 12


def test_refuses_current_data_raw_captures_and_unsafe_paths(tmp_path):
    for t in ("bkt/datasets/v3/M/42/", "bkt/samples/v3/XS-sortbug-repro/", "bkt/capture/", "bkt/", "bkt/datasets/M"):
        with pytest.raises(SystemExit):
            pv.main(["s3", "--target", t])
    kf = tmp_path / "keys"
    for keys, extra in ((["capture/capture-u200.tar.zst"], []),
                        (["capture/v3/capture-u200.tar.zst"], ["--allow-raw-capture"]),
                        (["datasets/v3/M/42/manifest.json"], ["--allow-raw-capture"])):
        kf.write_text("\n".join(keys))
        with pytest.raises(SystemExit):
            pv.main(["keys", "--target", "bkt", "--keys-file", str(kf)] + extra)
    v3 = tmp_path / "v3"
    v3.mkdir()
    for bad in ("/", str(v3), str(tmp_path / "missing")):
        with pytest.raises(SystemExit):
            pv.main(["paths", "--path", bad])


def test_deletes_only_old_datasets_and_the_named_paths_after_a_dry_run(tmp_path, capsys):
    data = tmp_path / "data"
    data.mkdir()
    for d, ver in (("M", "0.2.0"), ("S", "0.3.0"), ("pbtmp", None)):
        p = data / d
        p.mkdir()
        (p / "x.parquet").write_bytes(b"0" * 10)
        if ver:
            (p / "manifest.json").write_text(json.dumps({"version": ver}))
    pv.main(["local", "--root", str(data)])
    assert sorted(os.listdir(data)) == ["M", "S", "pbtmp"]          # dry run
    capsys.readouterr()
    pv.main(["local", "--root", str(data), "--delete"])
    out = json.loads(capsys.readouterr().out)
    assert sorted(os.listdir(data)) == ["S"] and out["left_old"] == 0
    with pytest.raises(SystemExit):
        pv.main(["local", "--root", "/"])
    capsys.readouterr()
    d = tmp_path / "raw" / "u200"
    d.mkdir(parents=True)
    (d / "logs.jsonl").write_text("x" * 10)
    f = tmp_path / "capture-u200.tar.zst"
    f.write_bytes(b"y" * 5)
    pv.main(["paths", "--path", str(tmp_path / "raw"), "--path", str(f)])
    assert d.exists() and f.exists()
    capsys.readouterr()
    pv.main(["paths", "--path", str(tmp_path / "raw"), "--path", str(f), "--delete"])
    out = json.loads(capsys.readouterr().out)
    assert out["bytes"] == 15 and out["left"] == 0 and not f.exists()


def test_classifies_occurrences_also_in_nested_parquet_columns():
    text = ('{"cloud.account.id":"%s"} s3://obench-data-%s/runs/x arn:aws:iam::%s:role/r '
            'note %s') % (N, N, N, N)
    assert pv._classify(text, [N]) == {"data_row": 1, "reference": 2, "other": 1}
    assert pv._classify("nothing here", [N]) == {"data_row": 0, "reference": 0, "other": 0}
    import io

    import pyarrow as pa
    import pyarrow.parquet as pq
    ev = pa.list_(pa.struct([pa.field("time", pa.timestamp("ns", tz="UTC")), pa.field("name", pa.string()),
                             pa.field("attributes", pa.map_(pa.string(), pa.string()))]))
    t = pa.table({"resource_attributes": pa.array([[("cloud.account.id", N)]], pa.map_(pa.string(), pa.string())),
                  "events": pa.array([[{"time": 1767227051125608914, "name": "e", "attributes": [("k", "v")]}]], ev),
                  "n": pa.array([1])})
    buf = io.BytesIO()
    pq.write_table(t, buf)
    text = pv._parquet_text(buf.getvalue())
    assert N in text and "cloud.account.id" in text and "e" in text
    assert pv._classify('"cluster_name": "%s:obench-x", "account": "%s"' % (N, N), [N])["reference"] == 2
