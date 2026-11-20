# SPDX-License-Identifier: Apache-2.0
"""Add a campaign to a running controller as its own engine instance (D-73 units, D-170 command).

    obench campaign add --spec campaigns/<spec>.yaml --stack SA=<run id> [--stack SB=<run id> ...]
        [--hold] [--replace] [--ttl <UTC time>] [--poll-s 60] [--wait-s 600] [--bindings /opt/obench-campaign/bindings.yaml]
        [--tree-from <unpacked tree> --tree-commit <40 hex>]

Run on the controller from its code tree (`deploy/campaign-add.sh` does it from an operator checkout). The instance
id is the spec's `name`. Before anything is written it checks:

- the spec is a file under `<src>/campaigns/` of the controller's code tree and loads; its name is a valid campaign
  id (and, with the Mission Control hub, a valid hub key `<deployment>-<name>`) and is not the controller's own
  campaign;
- `instances/<id>/` does not exist and the registry lists no campaign `<id>` (both unless `--replace`);
- every `--stack LOGICAL=RUN` names a stack the spec's jobs use, every job's stack is given, each run id is a stack of
  the controller's bindings, and `<home>/stacks/<run>/env.json` exists and names that run id;
- no other campaign holds a given stack: no lease to another campaign, and no other registered campaign whose
  engine unit is active has a job on it that has not ended.

It then writes `instances/<id>/bindings.yaml` (the controller's bindings with `home` = `instances/<id>/home`, the
engine unit, `status_s3` under `<status_s3><id>/`, the TTL, and only the given stacks, each `existing: true` with its
`account` and `env_from` = the controller's env.json of that run), `instances/<id>/instance.env` (SPEC, BINDINGS,
POLL_S), installs `infra/campaign/obench-campaign@.service` from the code tree when the installed copy differs,
enables and starts `obench-campaign@<id>`, and waits for the engine's first poll (its registry entry). The first poll
must show every job that needs no other job `checking` its existing stack, with no deploy: else the command fails
(a deploy phase also stops the unit). `--hold` puts every job behind the run signal `<job>-go` (bindings
`run_signals`); `obench campaign signal --bindings instances/<id>/bindings.yaml <job>-go` releases it.

Mission Control: the publisher reads the registry every cycle and publishes each registered campaign under its own
key (obench.mc.publish.MultiPublisher), so the new campaign appears without a restart; the command only reports
whether `obench-mc-publisher` is active.

`--replace` stops `obench-campaign@<id>` and moves `instances/<id>/` aside to `instances/<id>.replaced-<UTC time>/`
before it writes the new one (nothing is deleted).

Own code tree (D-173, `deploy/campaign-add.sh --tree <commit>`): the operator's checkout `git archive`s the commit
and unpacks it in a staging directory beside the shared tree, then runs this command from that tree with
`--tree-from <staging> --tree-commit <commit>`. The spec is read from the staging tree; after every check it becomes
`<home>/src-<id>` (an existing one only with `--replace`, moved aside), the bindings name it as `src` (the engine, its
code install on the clients and its merged report build use it; the publisher reads the instance's bindings, so its
spec, plans and explanations come from it too), and the drop-in
`/etc/systemd/system/obench-campaign@<id>.service.d/src.conf` sets the unit's working directory to its `harness/`.
Without `--tree-from` nothing of this happens and the instance runs from the shared tree, as before; a drop-in left by
an earlier instance of the same id is removed then.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
from pathlib import Path

import yaml

from ..env import TORN_DOWN
from .engine import TERMINAL
from .spec import HISTORICAL, load_bindings, load_spec

CAMPAIGN_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")        # the registry's and Mission Control's campaign id
LOGICAL = re.compile(r"^[A-Za-z][A-Za-z0-9]{0,15}$")
RUN_ID = re.compile(r"^[a-z][a-z0-9]{0,11}$")                  # a stack's run id (obench.env RUN_RX)
UNIT_FILE = "/etc/systemd/system/obench-campaign@.service"
DROPIN_DIR = "/etc/systemd/system/obench-campaign@%s.service.d"     # %s: the instance id
DROPIN = "src.conf"
COMMIT = re.compile(r"^[0-9a-f]{40}$")
DEPLOY_PHASES = ("queued", "deploying", "waiting_ready", "recovering")


class Refused(Exception):
    pass


def unit_name(cid: str) -> str:
    return "obench-campaign@%s.service" % cid


def run_sh(argv: list) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=120)


def parse_stacks(items) -> dict:
    out = {}
    for it in items or []:
        lg, sep, run = str(it).partition("=")
        if not sep or not LOGICAL.match(lg) or not RUN_ID.match(run):
            raise Refused("--stack %r: give LOGICAL=RUN, e.g. SA=<run id>" % it)
        if lg in out:
            raise Refused("--stack %s given twice" % lg)
        out[lg] = run
    if not out:
        raise Refused("give at least one --stack LOGICAL=RUN")
    if len(set(out.values())) != len(out):
        raise Refused("one run id is given for two stacks: %s" % out)
    return out


def _json(p: Path):
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


def _registry(root: dict) -> dict:
    d = _json(Path(root.get("registry") or Path(root["home"]) / "campaigns.json"))
    if isinstance(d, list):
        d = {"campaigns": d, "leases": []}
    return d if isinstance(d, dict) else {"campaigns": [], "leases": []}


def tree_dir(home: Path, cid: str) -> Path:
    """The code tree of an instance run from its own tree (--tree): /opt/obench-campaign/src-<id>."""
    return Path(home) / ("src-%s" % cid)


def instance_bindings(root: dict, cid: str, inst: Path, stacks: dict, runs: dict, hold: bool, ttl: str | None,
                      job_ids: list, src: Path | None = None) -> dict:
    """The instance's bindings: the controller's, with its own home, unit, status prefix, TTL and only the given
    stacks, each existing with its account and env_from."""
    b = dict(root)
    b["home"] = str(inst / "home")
    b["engine_unit"] = unit_name(cid)
    if src is not None:              # its own code tree: the engine, its client installs and its report build use it
        b["src"] = str(src)
    if root.get("status_s3"):
        b["status_s3"] = root["status_s3"].rstrip("/") + "/%s/" % cid
    if ttl:
        b["ttl"] = ttl
    b["stacks"] = {}
    for lg, run in stacks.items():
        sb = dict(runs[run])
        acct = sb.get("account") or ((sb.get("prefer") or [None])[0]) or "a"
        sb.update(existing=True, account=acct, env_from=str(Path(root["home"]) / "stacks" / run / "env.json"))
        b["stacks"][lg] = sb
    b.pop("run_signals", None)
    if hold:
        b["run_signals"] = {j: "%s-go" % j for j in job_ids}
    if root.get("commands_s3"):
        # the controller's commands prefix belongs to its own campaign: the instance gets the one of its own key
        b.pop("commands_s3")
        try:
            from ..mc.publish import campaign_key
            pfx = re.sub(r"commands/[^/]+/?$", "", root["commands_s3"])
            b["commands_s3"] = "%scommands/%s/" % (pfx, campaign_key(root["campaign_id"], cid))
        except (ValueError, KeyError):
            pass
    return b


def check(bindings_path: str, spec_rel: str, stacks: dict, replace: bool, sh=run_sh, tree_from=None,
          tree_commit=None) -> dict:
    """Every check of the module docstring, before anything is written. Returns what `add` writes. With
    `tree_from` (a code tree unpacked by deploy/campaign-add.sh --tree), the spec is read from that tree."""
    root = load_bindings(bindings_path)
    home, src = Path(root["home"]), Path(root.get("src") or Path(root["home"]) / "src")
    if tree_from is not None:
        src = Path(tree_from)
        if not (src / "harness" / "obench" / "campaign" / "engine.py").is_file():
            raise Refused("--tree-from %s: not a code tree (no harness/obench/campaign/engine.py)" % src)
        if not COMMIT.match(str(tree_commit or "")):
            raise Refused("--tree-commit %r: give the full 40-character commit the tree was archived from" % (
                tree_commit,))
    sp = (src / spec_rel).resolve()
    if sp.parent != (src / "campaigns").resolve() or sp.suffix != ".yaml" or not sp.is_file():
        raise Refused("--spec %s: not a .yaml file in %s/campaigns/ of the controller's code tree" % (spec_rel, src))
    spec = load_spec(str(sp))
    cid = str(spec.name)
    if not CAMPAIGN_ID.match(cid):
        raise Refused("spec name %r is not a campaign id (a-z, 0-9 and '-', at most 40)" % cid)
    if root.get("mc_hub"):
        from ..mc.publish import campaign_key
        try:
            campaign_key(root["campaign_id"], cid)
        except (ValueError, KeyError) as e:
            raise Refused("no Mission Control key for %s: %s" % (cid, e)) from None
    own = (_json(home / "state" / "campaign-state.json") or {}).get("campaign")
    if cid == own:
        raise Refused("%s is the controller's own campaign (%s/state), not an instance" % (cid, home))
    inst = home / "instances" / cid
    if tree_from is not None:
        final = tree_dir(home, cid)
        if src.resolve() == final.resolve():
            raise Refused("--tree-from %s is the instance's tree itself: unpack into a staging directory" % src)
        if final.exists() and not replace:
            raise Refused("code tree %s exists; --replace moves it aside" % final)
    reg = _registry(root)
    listed = [c for c in reg.get("campaigns") or [] if c.get("id") == cid]
    if not replace:
        if inst.exists():
            raise Refused("instance %s exists (%s); --replace moves it aside" % (cid, inst))
        if listed:
            raise Refused("the registry already lists campaign %s (home %s); --replace replaces it" % (
                cid, listed[0].get("home")))
    elif any(Path(c.get("home") or "") != inst / "home" for c in listed):
        raise Refused("the registry lists campaign %s with another home (%s): not an instance to replace" % (
            cid, listed[0].get("home")))
    used = {j.stack for j in spec.jobs if j.kind != HISTORICAL and j.stack}
    if set(stacks) != used:
        raise Refused("the spec's jobs use stacks %s; --stack gives %s" % (sorted(used), sorted(stacks)))
    runs = {sb.get("run_id"): sb for sb in (root.get("stacks") or {}).values() if sb.get("run_id")}
    for lg, run in stacks.items():
        if run not in runs:
            raise Refused("--stack %s=%s: %s is not a stack of the controller's bindings" % (lg, run, run))
        env = _json(home / "stacks" / run / "env.json")
        if not isinstance(env, dict):
            raise Refused("--stack %s=%s: no readable %s" % (lg, run, home / "stacks" / run / "env.json"))
        if env.get("run_id") != run:
            raise Refused("--stack %s=%s: %s names run %r" % (lg, run, home / "stacks" / run / "env.json",
                                                              env.get("run_id")))
        if env.get("state") in TORN_DOWN:
            raise Refused("--stack %s=%s: env.json says the stack is %s" % (lg, run, env.get("state")))
    for le in reg.get("leases") or []:
        if le.get("stack") in stacks.values() and le.get("leased_to") != cid:
            raise Refused("stack %s is leased to %s" % (le["stack"], le.get("leased_to")))
    for c in reg.get("campaigns") or []:
        if c.get("id") == cid or not c.get("engine_unit"):
            continue
        r = sh(["systemctl", "is-active", c["engine_unit"]])
        if (r.stdout or "").strip() != "active":
            continue
        st = _json(Path(c.get("state_path") or Path(c.get("home") or "") / "state" / "campaign-state.json")) or {}
        for jid, js in (st.get("jobs") or {}).items():
            if js.get("run") in stacks.values() and js.get("phase") not in TERMINAL + (HISTORICAL,):
                raise Refused("stack %s: job %s of campaign %s (%s, active) is %s" % (
                    js["run"], jid, c["id"], c["engine_unit"], js.get("phase")))
    jobs = [j for j in spec.jobs if j.kind != HISTORICAL]
    return {"root": root, "home": home, "src": src, "spec": spec, "spec_path": sp, "cid": cid, "inst": inst,
            "runs": runs, "jobs": jobs, "listed": listed, "tree_from": tree_from, "tree_commit": tree_commit}


def first_poll(c: dict, stacks: dict, entry: dict | None) -> tuple:
    """(ok, lines) from the instance's state after its first poll: every job without `needs` has left pending to
    `checking` its existing stack (or later), and no job was ever in a deploy phase."""
    st = _json(c["inst"] / "home" / "state" / "campaign-state.json") or {}
    lines, ok, deployed = [], bool(entry), False
    for j in c["jobs"]:
        js = (st.get("jobs") or {}).get(j.id) or {}
        hist = js.get("history") or []
        ph = js.get("phase")
        lines.append("job %s: %s (%s) on %s" % (j.id, ph, (hist[-1].get("note") if hist else "") or "-",
                                                stacks.get(j.stack)))
        if any(h.get("to") in DEPLOY_PHASES for h in hist) or ph in DEPLOY_PHASES:
            deployed, ok = True, False
            lines.append("  DEPLOY on an existing stack")
            continue
        if j.needs:
            continue
        first = hist[0] if hist else {}
        if not (first.get("to") == "checking" and str(first.get("note") or "").startswith("existing stack")):
            ok = False
            lines.append("  expected pending -> checking (existing stack %s)" % stacks.get(j.stack))
    return ok, lines, deployed


def _sh_ok(sh, argv):
    r = sh(argv)
    if r.returncode:
        raise Refused("%s: rc=%s %s" % (" ".join(argv), r.returncode, (r.stderr or "")[-300:]))


def add(bindings_path: str, spec_rel: str, stack_items, hold=False, replace=False, ttl=None, poll_s=60,
        wait_s=600, sh=run_sh, sleep=time.sleep, clock=time.time, out=print, tree_from=None, tree_commit=None) -> int:
    stacks = parse_stacks(stack_items)
    c = check(bindings_path, spec_rel, stacks, replace, sh=sh, tree_from=tree_from, tree_commit=tree_commit)
    cid, inst, root, src = c["cid"], c["inst"], c["root"], c["src"]
    unit = unit_name(cid)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(clock()))
    out("campaign %s: instance %s, spec %s (sha256 %s), stacks %s" % (
        cid, inst, c["spec_path"], c["spec"].hash[:12], ", ".join("%s=%s" % kv for kv in stacks.items())))
    if replace and inst.exists():
        sh(["sudo", "systemctl", "stop", unit])
        aside = inst.with_name("%s.replaced-%s" % (cid, stamp))
        inst.rename(aside)
        out("replaced: %s stopped, old instance moved to %s" % (unit, aside))
    own = None
    if tree_from is not None:
        own = tree_dir(c["home"], cid)
        if own.exists():                              # --replace (checked): the old tree goes aside, never deleted
            sh(["sudo", "systemctl", "stop", unit])
            own.rename(own.with_name("%s.replaced-%s" % (own.name, stamp)))
        Path(tree_from).rename(own)
        (own / ".obench-tree").write_text("%s\n" % tree_commit)
        c["spec_path"] = own / c["spec_path"].relative_to(Path(tree_from).resolve())
        src = own
        out("code tree: commit %s in %s" % (tree_commit, own))
    b = instance_bindings(root, cid, inst, stacks, c["runs"], hold, ttl, [j.id for j in c["jobs"]], src=own)
    (inst / "home").mkdir(parents=True)
    bp = inst / "bindings.yaml"
    bp.write_text(yaml.safe_dump(b, sort_keys=False))
    bp.chmod(0o600)
    (inst / "instance.env").write_text("SPEC=%s\nBINDINGS=%s\nPOLL_S=%d\n" % (c["spec_path"], bp, int(poll_s)))
    out("wrote %s and %s (ttl %s%s)" % (bp, inst / "instance.env", b.get("ttl"),
                                        ", held: run signals %s" % ", ".join(b["run_signals"].values())
                                        if hold else ""))
    uf = src / "infra" / "campaign" / "obench-campaign@.service"
    have = Path(UNIT_FILE)
    reload = False
    if not have.exists() or hashlib.sha256(have.read_bytes()).digest() != hashlib.sha256(uf.read_bytes()).digest():
        _sh_ok(sh, ["sudo", "install", "-m", "0644", str(uf), UNIT_FILE])
        reload = True
        out("installed %s from the code tree" % UNIT_FILE)
    dropin = Path(DROPIN_DIR % cid) / DROPIN
    if own is not None:
        # the unit's working directory is the instance's own tree, so its engine imports that tree's code
        (inst / DROPIN).write_text("[Service]\nWorkingDirectory=%s/harness\n" % own)
        _sh_ok(sh, ["sudo", "install", "-D", "-m", "0644", str(inst / DROPIN), str(dropin)])
        reload = True
        out("wrote %s: WorkingDirectory=%s/harness" % (dropin, own))
    elif dropin.exists():                             # an earlier instance of this id ran from its own tree
        _sh_ok(sh, ["sudo", "rm", "-f", str(dropin)])
        reload = True
        out("removed %s: the instance runs from the shared code tree" % dropin)
    if reload:
        _sh_ok(sh, ["sudo", "systemctl", "daemon-reload"])
    r = sh(["sudo", "systemctl", "enable", "--now", unit])
    if r.returncode:
        raise Refused("systemctl enable --now %s: rc=%s %s" % (unit, r.returncode, (r.stderr or "")[-300:]))
    out("started %s; waiting for its first poll (at most %d s)" % (unit, wait_s))
    t_end, entry = clock() + wait_s, None
    while True:
        entry = next((x for x in _registry(root).get("campaigns") or []
                      if x.get("id") == cid and x.get("last_poll_at") and Path(x.get("home") or "") == inst / "home"),
                     None)
        if entry or clock() > t_end:
            break
        sleep(5)
    ok, lines, deployed = first_poll(c, stacks, entry)
    for ln in lines:
        out(ln)
    if not entry:
        out("no first poll of %s within %d s: see %s/engine.log" % (unit, wait_s, inst))
    if deployed:
        sh(["sudo", "systemctl", "stop", unit])
        out("stopped %s: a job reached a deploy phase on an existing stack" % unit)
    pub = (sh(["systemctl", "is-active", "obench-mc-publisher"]).stdout or "").strip()
    if root.get("mc_hub"):
        from ..mc.publish import campaign_key
        out("Mission Control: publisher %s; it reads the registry every cycle and publishes this campaign as %s" % (
            pub or "unknown", campaign_key(root["campaign_id"], cid)))
    else:
        out("Mission Control: publisher %s; it reads the registry every cycle" % (pub or "unknown"))
    out("ADD=%s %s" % ("ok" if ok else "fail", cid))
    return 0 if ok else 3
