# SPDX-License-Identifier: Apache-2.0
"""Pre-built bulk bodies: the same documents as the Parquet path, in the same order, frame by frame."""
import io
import json

import pyarrow as pa
import pyarrow.parquet as pq

from obench.loaders import os_bulk, prebuilt
from obench.loaders.osdocs import docs

from test_loaders_telemetry import logs_batch


def _parquet(tmp_path, n=50):
    b = logs_batch()
    t = pa.Table.from_batches([b] * (n // 2))
    p = tmp_path / "data" / "logs" / "part-000000.parquet"
    p.parent.mkdir(parents=True)
    pq.write_table(t, p)
    return p, t


def test_build_matches_parquet_docs_and_splits_bodies(tmp_path):
    p, t = _parquet(tmp_path, 50)
    out = tmp_path / "pb" / "qlogs" / "part-000000.bulk.zst"
    e = prebuilt.build_one(("qlogs", str(p), str(out), 2000))       # tiny bodies: several frames
    assert e["docs"] == 50 and len(e["bodies"]) > 3
    assert sum(b[3] for b in e["bodies"]) == 50
    data = out.read_bytes()
    codec = pa.Codec("zstd")
    raw = b"".join(codec.decompress(data[o:o + c], decompressed_size=r, asbytes=True) for o, c, r, _ in e["bodies"])
    lines = raw.rstrip(b"\n").split(b"\n")
    assert lines[0::2] == [b'{"index":{}}'] * 50
    want = [json.loads(json.dumps(d, separators=(",", ":"), ensure_ascii=False))
            for b in t.to_batches() for d in docs(b, "qlogs")]
    assert [json.loads(x) for x in lines[1::2]] == want
    assert all(r <= 2000 or n == 1 for _, _, r, n in e["bodies"])
    import hashlib
    assert hashlib.sha256(raw).hexdigest() == e["raw_sha256"]


class FakeBody(io.BytesIO):
    pass


def test_loader_posts_prebuilt_bodies_to_the_index(tmp_path, monkeypatch):
    p, t = _parquet(tmp_path, 20)
    out = tmp_path / "pb" / "logs" / "part-000000.bulk.zst"
    e = prebuilt.build_one(("logs", str(p), str(out), 3000))
    e["path"] = "logs/part-000000.bulk.zst"

    class S3:
        def get_object(self, Bucket, Key):
            assert Key == "pfx/logs/part-000000.bulk.zst"
            return {"Body": FakeBody(out.read_bytes())}
    import boto3
    monkeypatch.setattr(boto3, "client", lambda *a, **k: S3())
    sent = []

    class Http:
        def __init__(self, *a, **k):
            pass

        def json(self, method, path, body, timeout_s=0, ndjson=False):
            sent.append((path, body))
            n = body.count(b"\n") // 2
            if len(sent) == 1:          # first body: one item throttled, re-sent alone
                return 200, {"errors": True, "items": [{"index": {"status": 429}}] + [{"index": {"status": 201}}] * (n - 1)}
            return 200, {"errors": False, "items": [{"index": {"status": 201}}] * n}
    monkeypatch.setattr(os_bulk, "OsHttp", Http)
    st = os_bulk._bulk_file((str(p), "logs", "obench-logs-r1", "https://x", "us-west-2",
                             {"prebuilt": {"entry": e, "bucket": "b", "prefix": "pfx"}}))
    assert st["docs"] == 20 and st["item_errors"] == 0 and st["item_retries_429"] == 1
    assert all(path.startswith("/obench-logs-r1/_bulk?filter_path=") for path, _ in sent)
    assert len(sent) == len(e["bodies"]) + 1
    assert sent[1][1].count(b"\n") == 2                               # the re-sent item only


def test_target_tables_agree_with_the_loaders():
    from obench import sweep
    from obench.drivers import ingest
    from obench.loaders import os_bulk, targets
    for t, (key, sig, _tmpl) in os_bulk.TARGETS.items():
        assert targets.OS_KEY[t] == key and targets.SIGNAL[t] == sig
        assert targets.shape_of(t) == ("qlogs" if t in ("qlogs", "qlogs_tpl") else sig)
    assert ingest.DEFAULT_TARGETS == sweep.TARGETS == {"os": ["logs", "spans", "qlogs"], "ch": ["logs", "spans"]}


def test_ensure_and_drop_targets(monkeypatch):
    import obench.loaders as L
    calls = []

    class Os:
        def ensure_index(self, env, t, recreate=False):
            calls.append(("os-ensure", t, recreate))

        def drop(self, env, t):
            calls.append(("os-drop", t))
            return t

    class Ch:
        def ensure_schema(self, env, t):
            calls.append(("ch-ensure", t))

        def drop(self, env):
            calls.append(("ch-drop",))
            return "db"
    monkeypatch.setattr(L, "OsLoader", Os)
    monkeypatch.setattr(L, "ChLoader", Ch)
    L.ensure_targets({}, "os", ["logs", "qlogs"], recreate=True)
    L.ensure_targets({}, "ch", ["logs", "spans"])
    assert L.drop_targets({}, "os", ["logs", "spans"]) == ["logs", "spans"] and L.drop_targets({}, "ch", ["logs"]) == ["db"]
    assert calls == [("os-ensure", "logs", True), ("os-ensure", "qlogs", True), ("ch-ensure", "logs"),
                     ("ch-ensure", "spans"), ("os-drop", "logs"), ("os-drop", "spans"), ("ch-drop",)]
