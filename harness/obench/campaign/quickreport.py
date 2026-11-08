# SPDX-License-Identifier: Apache-2.0
"""Build the merged full report of a finished quick run (D-73), as a background process the engine tracks.

    python -m obench.campaign.quickreport TASK.json

The engine writes TASK.json and starts this module detached; every poll it reads `<work>/progress.json`:
{state: building|ready|failed, step: merging|rendering|uploading, started, ended, error, pid, files: [{tier, path,
s3, bytes, sha256}]}. Steps:

1. merging: per tier, each group's conductor run directory is copied from its stack's client A (one `tar` over ssh)
   and merged into one run directory (obench.report.merge), recording the stack of each unit;
2. rendering: obench.report.build renders the full report (charts, drill-ins, every test's results, the QUICK MODE
   stamp) into `www/runs/<run>/quick-<tier>/`, then copies it to `www/quick-<tier>/`. A file with an account id
   left in it (obench.redact.find) fails the build;
3. uploading: both copies to the status prefix in S3, next to quick-<tier>.json. Only the newest `keep` runs are kept
   under www/runs/ and the status prefix's runs/.

Any error sets `failed` with the error; nothing falls back to another page. Publishing is the publisher's business.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import traceback

from ..redact import find


def _iso(t=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t if t is not None else time.time()))


class Progress:
    def __init__(self, path):
        self.path = path
        self.doc = {"state": "building", "step": "merging", "started": _iso(), "ended": None, "error": None,
                    "pid": os.getpid(), "files": []}
        self.write()

    def write(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.doc, f, indent=1)
        os.replace(tmp, self.path)

    def step(self, s):
        self.doc["step"] = s
        self.write()


def _sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def fetch(g: dict, dest: str, timeout=900) -> str:
    """Copy ~/runs/<conductor_run> of the group's client A to dest/<conductor_run>; returns the local path."""
    os.makedirs(dest, exist_ok=True)
    cr = g["conductor_run"]
    if g.get("local_dir"):             # tests and reruns: a directory already on this host
        return g["local_dir"]
    ssh = ["ssh", "-n", *g["ssh_args"], g["host"], "tar -C ~/runs -czf - %s" % cr]
    with subprocess.Popen(ssh, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as p1:
        p2 = subprocess.run(["tar", "-xzf", "-", "-C", dest], stdin=p1.stdout, capture_output=True, timeout=timeout)
        p1.stdout.close()
        err = p1.stderr.read().decode(errors="replace")
        p1.wait(timeout=60)
    if p1.returncode != 0 or p2.returncode != 0:
        raise RuntimeError("fetch %s from %s: ssh %s %s; tar %s %s" % (cr, g.get("stack"), p1.returncode, err[-300:],
                                                                      p2.returncode, p2.stderr[-300:]))
    return os.path.join(dest, cr)


def _s3(args, timeout=300):
    r = subprocess.run(["aws", "s3", *args, "--only-show-errors"], capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError("aws s3 %s: %s" % (args[0], r.stderr[-400:]))


def prune(runs_dir: str, keep: int) -> list:
    if not os.path.isdir(runs_dir):
        return []
    names = sorted(os.listdir(runs_dir), key=lambda n: os.path.getmtime(os.path.join(runs_dir, n)), reverse=True)
    gone = names[keep:]
    for n in gone:
        shutil.rmtree(os.path.join(runs_dir, n), ignore_errors=True)
    return gone


def run(task: dict, prog: Progress) -> None:
    www, work, label = task["www"], task["work"], task["run_label"]
    known = task.get("known") or []
    from ..report.build import build
    from ..report.merge import merge
    merged = {}
    for tier, groups in sorted(task["tiers"].items()):
        for g in groups:
            g["run_dir"] = fetch(g, os.path.join(work, "fetch"))
        merged[tier] = os.path.join(work, "merged", "quick-%s-%s" % (tier, label))
        merge(merged[tier], tier, groups, task.get("plan"), task.get("plan_order"), known)
    prog.step("rendering")
    out = {}
    for tier, md in merged.items():
        rd = os.path.join(www, "runs", label, "quick-%s" % tier)
        if os.path.exists(rd):
            shutil.rmtree(rd)
        build(md, rd, known_accounts=known)
        for f in sorted(os.listdir(rd)):
            p = os.path.join(rd, f)
            with open(p, errors="replace") as fh:
                left = find(fh.read(), known)
            if left:
                raise RuntimeError("account id left in %s (%d occurrences)" % (os.path.relpath(p, www), len(left)))
        cur = os.path.join(www, "quick-%s" % tier)
        tmp = cur + ".new"
        if os.path.exists(tmp):
            shutil.rmtree(tmp)
        shutil.copytree(rd, tmp)
        if os.path.exists(cur):
            shutil.rmtree(cur)
        os.replace(tmp, cur)
        out[tier] = (rd, cur)
    prog.step("uploading")
    s3 = task.get("status_s3")
    files = []
    for tier, (rd, cur) in out.items():
        for f in sorted(os.listdir(cur)):
            rel = "quick-%s/%s" % (tier, f)
            files.append({"tier": tier, "path": rel, "s3": (s3 + rel) if s3 else None,
                          "bytes": os.path.getsize(os.path.join(cur, f)), "sha256": _sha(os.path.join(cur, f)),
                          "run_copy": "runs/%s/%s" % (label, rel)})
        if s3:
            _s3(["cp", "--recursive", cur, s3 + "quick-%s/" % tier, "--sse", "AES256"])
            _s3(["cp", "--recursive", rd, s3 + "runs/%s/quick-%s/" % (label, tier), "--sse", "AES256"])
    gone = prune(os.path.join(www, "runs"), int(task.get("keep", 5)))
    if s3:
        for n in gone:
            _s3(["rm", "--recursive", s3 + "runs/%s/" % n])
    prog.doc["files"] = files
    prog.doc["pruned"] = gone
    if not task.get("keep_work"):
        shutil.rmtree(work + "/fetch", ignore_errors=True)
        shutil.rmtree(work + "/merged", ignore_errors=True)


def main(argv=None) -> int:
    a = argv if argv is not None else sys.argv[1:]
    with open(a[0]) as f:
        task = json.load(f)
    os.makedirs(task["work"], exist_ok=True)
    prog = Progress(os.path.join(task["work"], "progress.json"))
    try:
        run(task, prog)
        prog.doc.update(state="ready", ended=_iso())
    except Exception as e:  # noqa: BLE001  the engine reads the error from progress.json
        prog.doc.update(state="failed", ended=_iso(), error="%s: %s" % (type(e).__name__, str(e)[:600]),
                        traceback=traceback.format_exc()[-2000:])
    prog.write()
    return 0 if prog.doc["state"] == "ready" else 1


if __name__ == "__main__":
    sys.exit(main())
