#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Rotate a running stack's intra-run SSH key and ClickHouse TLS certificate in place, with no redeploy.

    rotate_keys.py --env /opt/obench-campaign/stacks/<run>/env.json --out REPORT.json [--dry-run]

Runs on the controller with the stack's operator key (env ssh.key_file) and reaches every host on its public IP.
Steps, each checked before the next:

1. preflight: every host answers; no conductor or loader runs on the clients;
2. record the old state: the old intra public key (from env intra_key.pub), and each ClickHouse node's TLS
   certificate SHA-256 fingerprint as served on 8443;
3. generate a new ed25519 intra key and a new per-run CA and server certificate (obench.env.make_tls) in a 0700
   work directory on the controller;
4. add the new public key to ~ubuntu/.ssh/authorized_keys on every host; install the new private key
   (/opt/obench/keys/intra) and CA (/opt/obench/tls/ca.pem) on the clients; install the new certificate, key and CA
   in /etc/clickhouse-server/tls on the ClickHouse nodes, then restart clickhouse-server one node at a time and wait
   for it to answer;
5. verify: the new key logs in to every host from the controller and from client A (private DNS, the path the
   harness uses); HTTPS from client A to every node verifies against the new CA and answers SELECT 1; each node
   serves the new certificate (fingerprint equal to the new one, different from the old one);
6. remove the old public key from authorized_keys on every host and check that the old key is refused everywhere;
7. update intra_key.pub in the controller's env.json and in the clients' env files (public key only);
8. delete the work directory (old and new private keys, CA key).

Nothing is uploaded to S3. The report holds fingerprints only, never key material.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "harness"))


def iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class Stack:
    def __init__(self, env_path: str):
        self.env_path = env_path
        self.env = json.load(open(env_path))
        self.run = self.env["run_id"]
        self.key = self.env["ssh"]["key_file"]
        if not os.path.exists(self.key):           # an env written on another host: the controller's key directory
            self.key = "/opt/obench-campaign/keys/obench-%s.pem" % self.run
        self.user = self.env["ssh"].get("user", "ubuntu")
        self.kh = str(Path(env_path).parent / "known_hosts")
        self.clients = [dict(c, role="client") for c in self.env["clients"]]
        self.ch = [dict(h, role="ch") for h in self.env["ch"]["hosts"]]
        self.hosts = self.clients + self.ch

    def ssh_args(self, key=None, batch=True):
        return ["-n", "-F", "/dev/null", "-i", key or self.key, "-o", "IdentitiesOnly=yes", "-o",
                "StrictHostKeyChecking=accept-new", "-o", "UserKnownHostsFile=%s" % self.kh, "-o", "ConnectTimeout=10",
                "-o", "BatchMode=yes" if batch else "BatchMode=no", "-o", "PasswordAuthentication=no"]

    def jump(self, h) -> list:
        """A host whose port 22 is closed to the controller is reached through client A (operator key)."""
        if not h.get("jump"):
            return []
        a = self.clients[0]
        pc = " ".join(["ssh", *[x for x in self.ssh_args() if x != "-n"], "-W", "%h:%p",
                       "%s@%s" % (self.user, a["public_ip"])])
        return ["-o", "ProxyCommand=" + pc]

    def addr(self, h) -> str:
        return h["private_ip"] if h.get("jump") else h["public_ip"]

    def sh(self, h, cmd, key=None, timeout=180, check=True):
        r = subprocess.run(["ssh", *self.ssh_args(key), *self.jump(h), "%s@%s" % (self.user, self.addr(h)), cmd],
                           capture_output=True, text=True, timeout=timeout)
        if check and r.returncode != 0:
            raise RuntimeError("%s %s: rc=%d %s" % (self.run, h["name"], r.returncode, r.stderr[-400:]))
        return r

    def put(self, h, local, remote, timeout=120):
        r = subprocess.run(["scp", *[a for a in self.ssh_args() if a != "-n"], *self.jump(h), local,
                            "%s@%s:%s" % (self.user, self.addr(h), remote)], capture_output=True, text=True,
                           timeout=timeout)
        if r.returncode != 0:
            raise RuntimeError("scp to %s %s: %s" % (self.run, h["name"], r.stderr[-300:]))


FP = ("echo | timeout 15 openssl s_client -connect {dns}:8443 -servername {dns} 2>/dev/null | "
      "openssl x509 -noout -fingerprint -sha256 | cut -d= -f2")


def fingerprints(st: Stack) -> dict:
    a = st.clients[0]
    out = {}
    for h in st.ch:
        r = st.sh(a, FP.format(dns=h["private_dns"]), check=False)
        out[h["name"]] = r.stdout.strip() or None
    return out


def cert_fp(path) -> str:
    r = subprocess.run(["openssl", "x509", "-in", str(path), "-noout", "-fingerprint", "-sha256"], capture_output=True,
                       text=True, check=True)
    return r.stdout.strip().split("=", 1)[1]


def key_fp(pub_path) -> str:
    return subprocess.run(["ssh-keygen", "-lf", str(pub_path)], capture_output=True, text=True,
                          check=True).stdout.split()[1]


def busy(st: Stack) -> list:
    out = []
    for c in st.clients:
        r = st.sh(c, "pgrep -af 'obench.cli run|obench.loaders.multi|obench.remote' | grep -v pgrep || true")
        if r.stdout.strip():
            out.append("%s: %s" % (c["name"], r.stdout.strip()[:200]))
    return out


def rotate(env_path: str, dry_run=False, log=print) -> dict:
    st = Stack(env_path)
    rep = {"run": st.run, "started": iso(), "hosts": [h["name"] for h in st.hosts], "steps": []}

    def step(name, **kw):
        rep["steps"].append(dict(kw, step=name, at=iso()))
        log("%s %s %s" % (st.run, name, json.dumps(kw, default=str)[:300]))

    for h in st.hosts:
        if st.sh(h, "true", check=False, timeout=40).returncode != 0 and h["role"] == "ch":
            h["jump"] = True
            st.sh(h, "true")
    rep["via_client_a"] = [h["name"] for h in st.hosts if h.get("jump")]
    b = busy(st)
    if b:
        raise RuntimeError("benchmark processes running: %s" % "; ".join(b))
    step("preflight", hosts=len(st.hosts))
    old_pub = st.env["intra_key"]["pub"].strip()
    old_body = old_pub.split()[1]
    old_fp = fingerprints(st)
    if not all(old_fp.values()):
        raise RuntimeError("no TLS fingerprint from %s" % [k for k, v in old_fp.items() if not v])
    rep["old"] = {"intra_pub_fingerprint": None, "tls_sha256": old_fp}
    work = Path(tempfile.mkdtemp(prefix="rotate-%s-" % st.run, dir="/opt/obench-campaign/rotate"
                                 if os.path.isdir("/opt/obench-campaign/rotate") else None))
    os.chmod(work, 0o700)
    try:
        (work / "old.pub").write_text(old_pub + "\n")
        rep["old"]["intra_pub_fingerprint"] = key_fp(work / "old.pub")
        # the old private key, only to prove afterwards that it is refused
        r = st.sh(st.clients[0], "sudo cat /opt/obench/keys/intra")
        (work / "old").write_text(r.stdout)
        os.chmod(work / "old", 0o600)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "obench-%s-intra-r%s" % (
            st.run, time.strftime("%Y%m%d")), "-f", str(work / "intra")], check=True)
        new_pub = (work / "intra.pub").read_text().strip()
        from obench.env import make_tls
        tls = make_tls(work, st.run, st.env["region"])
        new_fp = cert_fp(tls["server.crt"])
        rep["new"] = {"intra_pub_fingerprint": key_fp(work / "intra.pub"), "tls_sha256": new_fp,
                      "ca_sha256": cert_fp(tls["ca.pem"])}
        step("generated", intra=rep["new"]["intra_pub_fingerprint"], tls=new_fp)
        if dry_run:
            rep["dry_run"] = True
            return rep
        # 4. install
        q = shlex.quote(new_pub)
        for h in st.hosts:
            st.sh(h, "grep -qxF %s ~/.ssh/authorized_keys || echo %s >> ~/.ssh/authorized_keys" % (q, q))
        step("new_pub_added", hosts=len(st.hosts))
        for c in st.clients:
            st.put(c, str(work / "intra"), "/tmp/intra.new")
            st.put(c, str(tls["ca.pem"]), "/tmp/ca.pem.new")
            st.sh(c, "sudo install -o ubuntu -g ubuntu -m 600 /tmp/intra.new /opt/obench/keys/intra && "
                     "sudo install -o ubuntu -g ubuntu -m 644 /tmp/ca.pem.new /opt/obench/tls/ca.pem && "
                     "rm -f /tmp/intra.new /tmp/ca.pem.new")
        step("clients_installed")
        for h in st.ch:
            for f in ("server.crt", "server.key", "ca.pem"):
                st.put(h, str(tls[f]), "/tmp/%s.new" % f)
            st.sh(h, "sudo install -o clickhouse -g clickhouse -m 644 /tmp/server.crt.new /etc/clickhouse-server/tls/server.crt"
                     " && sudo install -o clickhouse -g clickhouse -m 600 /tmp/server.key.new "
                     "/etc/clickhouse-server/tls/server.key && sudo install -o clickhouse -g clickhouse -m 644 "
                     "/tmp/ca.pem.new /etc/clickhouse-server/tls/ca.pem && rm -f /tmp/*.new && "
                     "sudo systemctl restart clickhouse-server && for i in $(seq 1 120); do "
                     "clickhouse-client -q 'SELECT 1' >/dev/null 2>&1 && exit 0; sleep 2; done; exit 1", timeout=400)
            step("ch_restarted", node=h["name"])
        # 5. verify
        for h in st.hosts:
            r = st.sh(h, "hostname", key=str(work / "intra"), check=False)
            if r.returncode != 0:
                raise RuntimeError("new key refused by %s from the controller: %s" % (h["name"], r.stderr[-200:]))
        a = st.clients[0]
        names = " ".join(h["private_dns"] for h in st.hosts)
        r = st.sh(a, "for h in %s; do ssh -n -i /opt/obench/keys/intra -o IdentitiesOnly=yes -o BatchMode=yes "
                     "-o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 ubuntu@$h hostname || echo FAIL $h; done"
                  % names, check=False)
        if "FAIL" in r.stdout or r.returncode != 0:
            raise RuntimeError("new key from client A: %s %s" % (r.stdout[-300:], r.stderr[-300:]))
        step("new_key_ok", controller=len(st.hosts), client_a=len(st.hosts))
        py = ("import json,sys; sys.path.insert(0,'/home/ubuntu/obench/harness'); from obench.cli import load_env; "
              "from obench.backends.chhttp import ChHttp; e=load_env('/home/ubuntu/run/env-run.json'); h=ChHttp(e); "
              "print(json.dumps({x: h.post('SELECT 1', host=x)[0] for x in h.hosts}))")
        r = st.sh(a, "/opt/obench/venv/bin/python -c %s" % shlex.quote(py), check=False)
        try:
            https = json.loads(r.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise RuntimeError("HTTPS check: %s %s" % (r.stdout[-300:], r.stderr[-300:])) from None
        if not https or any(v != 200 for v in https.values()):
            raise RuntimeError("HTTPS with the new CA: %s" % https)
        served = fingerprints(st)
        bad = {k: v for k, v in served.items() if v != new_fp or v == old_fp.get(k)}
        if bad:
            raise RuntimeError("nodes not serving the new certificate: %s" % bad)
        rep["verify"] = {"https_select1": https, "tls_served": served}
        step("tls_ok", nodes=len(served))
        # 6. old key out
        for h in st.hosts:
            st.sh(h, "grep -vF %s ~/.ssh/authorized_keys > ~/.ssh/ak.new; chmod 600 ~/.ssh/ak.new; "
                     "mv ~/.ssh/ak.new ~/.ssh/authorized_keys; grep -cF %s ~/.ssh/authorized_keys || true"
                  % (shlex.quote(old_body), shlex.quote(old_body)))
        refused = {}
        for h in st.hosts:
            r = st.sh(h, "hostname", key=str(work / "old"), check=False)
            refused[h["name"]] = r.returncode != 0 and "Permission denied" in r.stderr
            r2 = st.sh(h, "hostname", key=str(work / "intra"), check=False)
            if r2.returncode != 0:
                raise RuntimeError("new key refused by %s after removing the old one" % h["name"])
        if not all(refused.values()):
            raise RuntimeError("old key still accepted by %s" % [k for k, v in refused.items() if not v])
        r = st.sh(a, "for h in %s; do ssh -n -i /opt/obench/keys/intra -o IdentitiesOnly=yes -o BatchMode=yes "
                     "-o ConnectTimeout=10 ubuntu@$h true || echo FAIL $h; done" % names, check=False)
        if "FAIL" in r.stdout:
            raise RuntimeError("client A lost access after the old key was removed: %s" % r.stdout[-200:])
        rep["verify"]["old_key_refused"] = refused
        step("old_key_removed", refused=sum(refused.values()))
        # 7. public key in the env files
        st.env["intra_key"]["pub"] = new_pub
        st.env["intra_key"]["rotated_at"] = iso()
        st.env["intra_key"].pop("s3", None)
        st.env["ch"]["ca_rotated_at"] = iso()
        tmp = env_path + ".tmp"
        Path(tmp).write_text(json.dumps(st.env, indent=1, sort_keys=True))
        os.replace(tmp, env_path)
        pyc = ("import json,os,sys\nfor p in ('/home/ubuntu/run/env.json','/home/ubuntu/run/env-run.json',"
               "'/opt/obench/env.json'):\n    if not os.path.exists(p): continue\n    e=json.load(open(p))\n"
               "    if isinstance(e.get('intra_key'),dict):\n        e['intra_key']['pub']=sys.argv[1]; "
               "e['intra_key'].pop('s3',None)\n        json.dump(e,open(p,'w'),indent=1,sort_keys=True)\n")
        for c in st.clients:
            st.sh(c, "sudo python3 -c %s %s" % (shlex.quote(pyc), shlex.quote(new_pub)), check=False)
        step("env_updated")
        rep["ended"] = iso()
        rep["ok"] = True
        return rep
    finally:
        shutil.rmtree(work, ignore_errors=True)
        rep["work_removed"] = not work.exists()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="rotate_keys.py")
    ap.add_argument("--env", required=True, action="append")
    ap.add_argument("--out", required=True)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    out, rc = {}, 0
    for e in a.env:
        try:
            out[e] = rotate(e, a.dry_run)
        except Exception as ex:  # noqa: BLE001  the next stack is not attempted after a failure
            out[e] = {"ok": False, "error": "%s: %s" % (type(ex).__name__, ex), "at": iso()}
            rc = 1
            Path(a.out).write_text(json.dumps(out, indent=1))
            break
    Path(a.out).write_text(json.dumps(out, indent=1))
    print(json.dumps({k: {"ok": v.get("ok"), "error": v.get("error")} for k, v in out.items()}))
    return rc


if __name__ == "__main__":
    sys.exit(main())
