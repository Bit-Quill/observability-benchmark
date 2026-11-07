# SPDX-License-Identifier: Apache-2.0
"""Host facts for bootstrap reports and qualification (stdlib only).

  facts ROLE STEP RC   -> bootstrap report JSON on stdout
  datadev              -> the unpartitioned, unmounted EBS data disk (e.g. /dev/nvme1n1)
"""
import glob
import json
import os
import platform
import subprocess
import sys
import time
import urllib.request


def imds(path):
    try:
        tok = urllib.request.urlopen(urllib.request.Request(
            "http://169.254.169.254/latest/api/token", method="PUT",
            headers={"X-aws-ec2-metadata-token-ttl-seconds": "300"}), timeout=3).read().decode()
        return urllib.request.urlopen(urllib.request.Request(
            "http://169.254.169.254/latest/meta-data/" + path, headers={"X-aws-ec2-metadata-token": tok}),
            timeout=3).read().decode()
    except Exception:
        return None


def sh(*cmd):
    try:
        return subprocess.run(list(cmd), capture_output=True, text=True, timeout=30).stdout.strip()
    except Exception:
        return ""


def meminfo():
    out = {}
    for line in open("/proc/meminfo"):
        k, v = line.split(":", 1)
        out[k] = int(v.split()[0])
    return out


def lscpu():
    out = {}
    for line in sh("lscpu").splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            out[k.strip()] = v.strip()
    return out


def audit():
    m = meminfo()
    c = lscpu()
    gov = glob.glob("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor")
    osr = {}
    for line in open("/etc/os-release"):
        if "=" in line:
            k, v = line.rstrip().split("=", 1)
            osr[k] = v.strip('"')
    return {
        "instance_id": imds("instance-id"), "instance_type": imds("instance-type"), "ami": imds("ami-id"),
        "az": imds("placement/availability-zone"), "az_id": imds("placement/availability-zone-id"),
        "cpu_model": c.get("Model name"), "vendor": c.get("Vendor ID"), "nproc": os.cpu_count(),
        "threads_per_core": c.get("Thread(s) per core"), "numa_nodes": c.get("NUMA node(s)"),
        "mem_total_kb": m.get("MemTotal"), "kernel": platform.release(), "os": osr.get("PRETTY_NAME"),
        "governor": open(gov[0]).read().strip() if gov else None,
        "clocksource": open("/sys/devices/system/clocksource/clocksource0/current_clocksource").read().strip(),
        "chrony": sh("chronyc", "-n", "tracking").splitlines()[:6],
        "python": platform.python_version(),
    }


def datadev():
    root_src = sh("findmnt", "-no", "SOURCE", "/")
    root_disk = sh("lsblk", "-no", "PKNAME", root_src) if root_src else ""
    for d in sorted(glob.glob("/sys/block/nvme*n1")):
        name = os.path.basename(d)
        if name == root_disk:
            continue
        parts = [p for p in os.listdir(d) if p.startswith(name + "p")]
        dev = "/dev/" + name
        if parts or sh("lsblk", "-no", "MOUNTPOINT", dev):
            continue
        return dev
    return ""


def facts(role, step, rc):
    name = open("/opt/obench/name").read().strip() if os.path.exists("/opt/obench/name") else None
    out = {"name": name, "role": role, "step": step, "rc": int(rc), "ok": int(rc) == 0 and step == "done",
           "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **audit()}
    if role == "ch":
        out["ch_version"] = sh("clickhouse-client", "-q", "SELECT version()")
        out["ch_git_hash"] = sh("clickhouse-client", "-q",
                                "SELECT value FROM system.build_options WHERE name = 'GIT_HASH'")
        sf = "/opt/obench/bootstrap/sha512.txt"
        out["sha512"] = open(sf).read().splitlines() if os.path.exists(sf) else []
        out["data_mount"] = sh("findmnt", "-no", "SOURCE,FSTYPE,OPTIONS", "/var/lib/clickhouse")
    log = "/var/log/obench-bootstrap.log"
    if not out["ok"] and os.path.exists(log):
        out["log_tail"] = open(log, errors="replace").read()[-3000:]
    return out


if __name__ == "__main__":
    if sys.argv[1] == "facts":
        print(json.dumps(facts(*sys.argv[2:5]), indent=1))
    elif sys.argv[1] == "datadev":
        print(datadev())
    elif sys.argv[1] == "audit":
        print(json.dumps(audit(), indent=1))
