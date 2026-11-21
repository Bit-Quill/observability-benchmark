#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Package the obench modules the Mission Control publisher imports, for its flat install (D-192).

The publisher runs as files beside each other on a controller (/opt/obench-mc, infra/mission-control/publisher-install.sh,
or a temporary directory for deploy/mc-hub.sh backfill and detach), where publish.py is a script with no parent
package and the controller's own `obench` is the engine's code tree, which can be older. The modules publish.py
imports from `obench_mc_lib` are copied here as that package, with every module they import relatively (found in
their source at module level), so the publisher runs the code of its own commit. An import inside a function of a
packaged module is not followed: the publisher calls none of those functions (obench.mergefail.read_json reads a run
folder), and harness/tests/test_d191_publisher.py runs the installed publisher over results that reach every call it makes.

  python3 tools/mc_publisher_lib.py OUT.tgz     write the package (obench_mc_lib/...) and print its modules

An absolute `obench` import in a packaged module is refused: it would resolve to the engine's tree.
"""
import ast
import io
import os
import sys
import tarfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OBENCH = os.path.join(ROOT, "harness", "obench")
PUBLISH = os.path.join(OBENCH, "mc", "publish.py")
PKG = "obench_mc_lib"


def _mod_file(mod: str) -> str:
    """'report.floor' -> harness/obench/report/floor.py (a package's __init__.py is not packaged: it is empty here)."""
    p = os.path.join(OBENCH, *mod.split("."))
    if os.path.isfile(p + ".py"):
        return p + ".py"
    raise SystemExit("%s: no module obench.%s" % (PKG, mod))


def _resolve(mod: str, node: ast.ImportFrom) -> list:
    """The obench modules a relative `from` import in module `mod` (dotted, below obench) names."""
    pkg = mod.split(".")[:-1]                   # the module's package, below obench
    if node.level - 1 > len(pkg):
        raise SystemExit("%s: obench.%s imports above the obench package" % (PKG, mod))
    base = pkg[:len(pkg) - (node.level - 1)]
    pre = ".".join(base + ([node.module] if node.module else []))
    out = []
    for a in node.names:
        cand = (pre + "." + a.name) if pre else a.name
        out.append(cand if os.path.isfile(os.path.join(OBENCH, *cand.split(".")) + ".py") else pre)
    return [m for m in out if m]


def modules() -> list:
    """Every obench module (dotted, below obench) the publisher needs: its obench_mc_lib imports and their closure."""
    todo = []
    for node in ast.walk(ast.parse(open(PUBLISH, encoding="utf-8").read())):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and (node.module or "").split(".")[0] == PKG:
            sub = node.module[len(PKG) + 1:]
            for a in node.names:
                cand = (sub + "." + a.name) if sub else a.name
                todo.append(cand if os.path.isfile(os.path.join(OBENCH, *cand.split(".")) + ".py") else sub)
    seen = []
    while todo:
        m = todo.pop(0)
        if m in seen:
            continue
        seen.append(m)
        tree = ast.parse(open(_mod_file(m), encoding="utf-8").read())
        for node in tree.body:              # module-level imports; one inside a function is not followed
            if isinstance(node, ast.ImportFrom) and node.level:
                todo += _resolve(m, node)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)) and not getattr(node, "level", 0):
                names = [node.module or ""] if isinstance(node, ast.ImportFrom) else [a.name for a in node.names]
                if any(n.split(".")[0] == "obench" for n in names):
                    raise SystemExit("%s: obench.%s imports obench absolutely: it would be the engine's tree" % (PKG, m))
    return sorted(seen)


def write(out: str) -> list:
    mods = modules()
    files = {PKG + "/__init__.py": b""}
    for m in mods:
        parts = m.split(".")
        for i in range(1, len(parts)):
            files["/".join([PKG] + parts[:i]) + "/__init__.py"] = b""
        files["/".join([PKG] + parts) + ".py"] = open(_mod_file(m), "rb").read()
    with tarfile.open(out, "w:gz") as t:
        for name in sorted(files):
            ti = tarfile.TarInfo(name)
            ti.size, ti.mode, ti.mtime = len(files[name]), 0o644, 0
            t.addfile(ti, io.BytesIO(files[name]))
    return mods


def main(argv=None) -> int:
    a = sys.argv[1:] if argv is None else argv
    if len(a) != 1 or a[0].startswith("-"):
        sys.exit(__doc__)
    print(" ".join(write(a[0])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
