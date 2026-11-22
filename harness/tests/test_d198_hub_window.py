# SPDX-License-Identifier: Apache-2.0
"""D-198: the real deploy/mc-up.sh (and the deploy/mc-allow.sh it calls), as deploy/mc-hub.sh attach runs it, against
a fake `aws`, `ssh`, `scp` and gate check (no network). While the old allowlist is still served this host sends
anonymous requests only; the deny proof with credentials runs once, after the new list has answered three anonymous
probes in a row; a failed proof stops the attach before anything is uploaded; every list the stack is given is
inside the final one."""
import os
import subprocess
import tarfile

import test_mc_hub_deploy as H

# exit codes per call of a phase, in order ("0 1 0": pass, fail, pass); calls past the list pass. Every call is also
# written to aws.log, so its order against the stack changes and the upload can be read from one file.
FAKE_VERIFY = """#!/bin/bash
echo "$1" >> "$LOG/verify.log"
echo "VERIFY $1" >> "$LOG/aws.log"
n=$(grep -c "^$1$" "$LOG/verify.log")
v="SEQ_$1"; read -r -a seq <<< "${!v:-}"
rc=${seq[$((n - 1))]:-0}
[ "$rc" = 0 ] && { echo "VERIFY $1=ok"; exit 0; }
echo "FAIL not allowlisted, no credentials -> 403 from the allowlist (want 403, got 401, header ok=0)"
echo "VERIFY $1=fail"; exit "$rc"
"""
OPERATOR = "198.51.100.0/24"       # the host this runs on leaves through this range (OBENCH_PROBE_IP)


def setup(tmp_path):
    t, b, log = H.tree(tmp_path, real_mc_up=True)
    H._exe(t / "mission-control" / "verify.sh", FAKE_VERIFY)
    for f in ("infra/mission-control/publisher-install.sh", "harness/obench/mc/tunnel_server.py"):
        (t / f).parent.mkdir(parents=True, exist_ok=True)
        (t / f).write_text("")
    app = tmp_path / "app"
    app.mkdir()
    (app / "index.html").write_text("<html>")
    with tarfile.open(tmp_path / "app.tgz", "w:gz") as tf:
        tf.add(app / "index.html", arcname="index.html")
    # the hub as the attaches before left it: two controllers and the operator range
    (log / "s3" / "hubb" / "admin").mkdir(parents=True)
    (log / "s3" / "hubb" / "admin" / "allowlist.txt").write_text(
        "%s/32 # controller d0\n%s # operator\n" % (H.OTHER, OPERATOR))
    return t, b, log


def attach(tmp_path, t, b, log, **env):
    e = dict(MC_GATE_POLL_S="0", MC_UP_PUBLISH_WAIT_S="0", STACK_CIDRS="%s/32,%s" % (H.OTHER, OPERATOR), **env)
    return H.hub(tmp_path, t, b, log, "attach", "--deployment", "d1", "--app", str(tmp_path / "app.tgz"),
                 *H.CTL_ARGS, **e)


def events(log):
    """aws.log as (kind, value): the stack's allowlists, the gate phases, the app upload, in order."""
    out = []
    for ln in (log / "aws.log").read_text().splitlines():
        if ln.startswith("VERIFY "):
            out.append(("verify", ln.split()[1]))
        elif "cloudformation deploy" in ln:
            out.append(("stack", ln.split("AllowedCidrs=")[1].split()[0]))
        elif "update-stack" in ln:
            out.append(("stack", ln.split("ParameterValue='")[1].split("'")[0]))
        elif ln.startswith("s3 sync") and "/app/" in ln and not ln.split()[2].startswith("s3://"):
            out.append(("upload", ""))
    return out


def test_attach_waits_anonymously_while_the_old_list_is_served_then_proves_once(tmp_path):
    t, b, log = setup(tmp_path)
    # the old list (which holds this host) is served for two probes, then the narrowed one
    r = attach(tmp_path, t, b, log, SEQ_outside="1 1 0 0 0", SEQ_listed="1 0")
    assert r.returncode == 0, r.stdout + r.stderr
    ev = events(log)
    phases = [v for k, v in ev if k == "verify"]
    assert phases == ["outside"] * 5 + ["deny", "allow"] + ["outside"] * 3 + ["deny", "listed", "listed"]
    assert "not served yet: anonymous probe 1 of 18 got HTTP 401" in r.stdout
    assert "gate checks failed" not in r.stdout and "retrying" not in r.stdout
    # the first credentialed request from here (deny) only after three anonymous 403s in a row, the upload after it
    first_deny, upload = ev.index(("verify", "deny")), ev.index(("upload", ""))
    assert [v for k, v in ev[first_deny - 3:first_deny]] == ["outside"] * 3 and first_deny < upload
    # every list the stack gets is inside the final list: nothing outside the old and the new list is ever served
    final = {H.CTL + "/32", H.OTHER + "/32", OPERATOR}
    stacks = [set(v.split(",")) for k, v in ev if k == "stack"]
    assert stacks[0] == {H.CTL + "/32", H.OTHER + "/32"} and stacks[-1] == final
    assert all(s <= final for s in stacks)
    assert "MC-HUB=ok attached d1" in r.stdout


def test_the_anonymous_passes_must_be_consecutive(tmp_path):
    t, b, log = setup(tmp_path)
    r = attach(tmp_path, t, b, log, SEQ_outside="0 0 1 0 0 0")
    assert r.returncode == 0, r.stdout + r.stderr
    phases = (log / "verify.log").read_text().split()
    assert phases[:7] == ["outside"] * 6 + ["deny"]


def test_a_failed_first_proof_refuses_the_attach_before_any_upload(tmp_path):
    t, b, log = setup(tmp_path)
    old = (log / "s3" / "hubb" / "admin" / "allowlist.txt").read_text()
    r = attach(tmp_path, t, b, log, SEQ_deny="1 0 0")
    assert r.returncode != 0 and "MC-UP=refused" in r.stderr and "not retried" in r.stderr
    assert (log / "verify.log").read_text().split() == ["outside"] * 3 + ["deny"]       # no second proof
    ev = events(log)
    assert ("upload", "") not in ev and "bash -s" not in (log / "ssh.log").read_text()  # nothing installed
    # the stack keeps the narrower list (the controllers'), the kept list is unchanged, the lock is released
    assert [set(v.split(",")) for k, v in ev if k == "stack"] == [{H.CTL + "/32", H.OTHER + "/32"}]
    assert H.kept(log) == old
    assert not (log / "s3" / "hubb" / "admin" / "allowlist.lock").exists()


def test_a_list_that_is_never_served_refuses_without_a_credentialed_request(tmp_path):
    t, b, log = setup(tmp_path)
    r = attach(tmp_path, t, b, log, SEQ_outside=" ".join(["1"] * 5), MC_GATE_POLL_N="5")
    assert r.returncode != 0 and "still not denied after 5 anonymous probes" in r.stderr
    assert (log / "verify.log").read_text().split() == ["outside"] * 5 and ("upload", "") not in events(log)


def test_content_without_credentials_stops_at_once(tmp_path):
    t, b, log = setup(tmp_path)
    r = attach(tmp_path, t, b, log, SEQ_outside="3")
    assert r.returncode != 0 and "gate is open" in r.stderr
    assert (log / "verify.log").read_text().split() == ["outside"] and ("upload", "") not in events(log)


def test_verify_outside_phase_sends_one_anonymous_request(tmp_path):
    """mission-control/verify.sh outside: one curl, no credentials, no SSH; 0 on the resource policy's 403, 1 on the
    authorizer's 401, 3 on 2xx."""
    b = tmp_path / "bin"
    log = tmp_path / "log"
    log.mkdir()
    H._exe(b / "curl", """#!/bin/bash
echo "curl $*" >> "$LOG/curl.log"
[ -t 0 ] || { read -r l && echo "STDIN $l" >> "$LOG/curl.log"; }
o=""; while [ $# -gt 0 ]; do [ "$1" = -o ] && o=$2; shift; done
[ -n "$o" ] && [ "$o" != /dev/null ] && echo "$BODY" > "$o"
printf '%s' "$CODE"
""")
    H._exe(b / "ssh", "#!/bin/sh\necho ssh >> \"$LOG/curl.log\"\n")
    H._exe(b / "aws", "#!/bin/sh\necho aws >> \"$LOG/curl.log\"\n")
    args = ["bash", str(H.ROOT / "mission-control" / "verify.sh"), "outside", "--url", "https://mc.example/mc/",
            "--secret-id", "s", "--ssh-key", "k", "--ssh-host", "u@" + H.CTL, "--known-hosts", "kh"]
    for code, body, want in (("403", "User is not authorized ... with an explicit deny in a resource-based policy", 0),
                             ("403", "source address not allowed", 1), ("401", "authentication required", 1),
                             ("200", "[]", 3)):
        (log / "curl.log").write_text("")
        e = dict(os.environ, PATH="%s%s%s" % (b, os.pathsep, os.environ["PATH"]), LOG=str(log), CODE=code, BODY=body)
        r = subprocess.run(args, capture_output=True, text=True, env=e, timeout=30, stdin=subprocess.DEVNULL)
        assert r.returncode == want, (code, body, r.stdout + r.stderr)
        calls = (log / "curl.log").read_text().splitlines()
        assert len(calls) == 1 and calls[0].startswith("curl ") and " -K " not in calls[0], calls
