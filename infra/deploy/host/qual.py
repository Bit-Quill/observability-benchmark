# SPDX-License-Identifier: Apache-2.0
"""Host qualification probes (stdlib + fio/sysbench/iperf3), JSON on stdout. Run on the host being qualified.

  audit                       host audit (TC-ENV-01)
  fio DIR SECONDS             seq read/write 1 MiB and random read/write 4 KiB, direct IO, iodepth 32 (TC-ENV-02)
  sysbench THREADS SECONDS    sysbench cpu events/s (TC-ENV-04)
  iperf-server                one-shot iperf3 server on port 5201, daemonized (TC-ENV-03 target)
  iperf-client HOST SECONDS   iperf3 -P 8 to HOST (TC-ENV-03 source)
"""
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from facts import audit  # noqa: E402


def run(cmd, timeout=900):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise SystemExit(f"{cmd[0]} failed rc={p.returncode}: {p.stderr[-1500:]}")
    return p.stdout


def fio(d, secs):
    out = {}
    path = os.path.join(d, "obench-fio.dat")
    jobs = [("seqread", "read", "1M"), ("seqwrite", "write", "1M"), ("randread", "randread", "4k"),
            ("randwrite", "randwrite", "4k")]
    try:
        for name, rw, bs in jobs:
            sudo = [] if os.geteuid() == 0 else ["sudo", "-n"]
            j = json.loads(run(sudo + ["fio", "--name", name, "--filename", path, "--size", "4G", "--rw", rw, "--bs", bs,
                                "--direct", "1", "--ioengine", "libaio", "--iodepth", "32", "--numjobs", "1",
                                "--time_based", "--runtime", str(secs), "--ramp_time", "2", "--group_reporting",
                                "--output-format", "json"]))
            job = j["jobs"][0]
            side = job["read"] if "read" in rw else job["write"]
            out[name] = {"iops": round(side["iops"], 1), "mib_s": round(side["bw_bytes"] / 2**20, 2),
                         "lat_p99_us": round(side.get("clat_ns", {}).get("percentile", {}).get("99.000000", 0) / 1e3, 1)}
    finally:
        subprocess.run((["sudo", "-n"] if os.geteuid() else []) + ["rm", "-f", path], capture_output=True)
    return out


def sysbench(threads, secs):
    txt = run(["sysbench", "cpu", f"--threads={threads}", f"--time={secs}", "run"])
    for line in txt.splitlines():
        if "events per second" in line:
            return {"threads": int(threads), "events_per_s": float(line.split(":")[1])}
    raise SystemExit("sysbench output not understood")


def iperf_client(host, secs):
    j = json.loads(run(["iperf3", "-c", host, "-P", "8", "-t", str(secs), "-J"], timeout=int(secs) + 60))
    e = j["end"]
    return {"host": host, "sent_gbps": round(e["sum_sent"]["bits_per_second"] / 1e9, 3),
            "received_gbps": round(e["sum_received"]["bits_per_second"] / 1e9, 3),
            "retransmits": e["sum_sent"].get("retransmits")}


if __name__ == "__main__":
    c = sys.argv[1]
    if c == "audit":
        r = audit()
    elif c == "fio":
        r = fio(sys.argv[2], int(sys.argv[3]))
    elif c == "sysbench":
        r = sysbench(sys.argv[2], int(sys.argv[3]))
    elif c == "iperf-server":
        subprocess.run(["pkill", "-f", "iperf3 -s"], capture_output=True)
        run(["iperf3", "-s", "-D", "-1", "-p", "5201"])
        r = {"started": True}
    elif c == "iperf-client":
        r = iperf_client(sys.argv[2], int(sys.argv[3]))
    else:
        raise SystemExit(f"unknown probe {c}")
    print(json.dumps(r))
