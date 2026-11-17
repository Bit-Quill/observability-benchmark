# SPDX-License-Identifier: Apache-2.0
"""The code tree the engine ships to the clients holds everything the round report reads: the report build on a
client runs tools/workloads_appendix.py, which reads docs/ and samples/. Before they were shipped, every client-side
report build failed with FileNotFoundError (samples/M.pools.json) and left no report."""
import os
import subprocess
import sys
import tarfile
import types
from pathlib import Path

from obench.campaign import engine

ROOT = Path(__file__).resolve().parents[2]


def test_engine_and_client_tree_hash_cover_the_same_files():
    h, n = engine.treehash(str(ROOT))
    out = subprocess.run([sys.executable, str(ROOT / "tools" / "treehash.py"), str(ROOT)], capture_output=True,
                         text=True, check=True).stdout.split()
    assert out == [h, str(n)]
    import ast
    tree = ast.parse((ROOT / "tools" / "treehash.py").read_text())
    lists = [ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
             and any(getattr(t, "id", None) == "CODE_TREE" for t in n.targets)]
    assert lists == [engine.CODE_TREE]


def test_the_shipped_tree_builds_the_report_appendix(tmp_path):
    (tmp_path / "home" / "state").mkdir(parents=True)
    fake = types.SimpleNamespace(src=ROOT, home=tmp_path / "home")
    tb, h, _ = engine.Engine.code_tarball(fake)
    client = tmp_path / "client"
    with tarfile.open(tb) as t:
        names = t.getnames()
        t.extractall(client)
    for top in ("docs", "samples", "tools", "README.md"):
        assert any(x == top or x.startswith(top + "/") for x in names), top
    assert engine.treehash(str(client))[0] == h          # what the clients check is what the engine shipped
    out = tmp_path / "wa.json"
    r = subprocess.run([sys.executable, str(client / "tools" / "workloads_appendix.py"), "--json", str(out)],
                       cwd=client, capture_output=True, text=True, timeout=600,
                       env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
    assert r.returncode == 0, r.stderr[-2000:]
    assert out.stat().st_size > 0


def test_a_stack_deployed_by_hand_gets_the_engine_s_code_tree():
    # the stack shipped no plans/, tools/ or docs/: `obench run --plan ../plans/...` and its report build failed
    from obench import env
    assert tuple(env.CODE_DIRS) == tuple(engine.CODE_TREE)
