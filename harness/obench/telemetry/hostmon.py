# SPDX-License-Identifier: Apache-2.0
"""1 s host sampler (stdlib only; runs under the system python3 as a systemd service on every host).

Each sample is one JSON line with rates over the last interval: CPU busy/iowait/steal percent (total and the busiest
core), memory (kB), load, disk read/write bytes, IOs and utilisation per NVMe device, network bytes per interface.
Samples are written in 10 s chunk files `<name>-<chunk_start_epoch>.jsonl`; each closed chunk is uploaded to
s3://BUCKET/PREFIX/ when --bucket is given (boto3 from the system packages), so collectors read every host the same
way. The loop sleeps to absolute 1 s deadlines, so sampling does not drift.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import threading
import time


def read_stat():
    cpus = {}
    procs = 0
    with open("/proc/stat") as f:
        for line in f:
            if line.startswith("cpu"):
                p = line.split()
                cpus[p[0]] = [int(x) for x in p[1:9]]
            elif line.startswith("procs_running"):
                procs = int(line.split()[1])
    return cpus, procs


def read_mem():
    out = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, v = line.split(":", 1)
            if k in ("MemTotal", "MemAvailable", "MemFree", "Cached", "Dirty", "Buffers", "AnonPages"):
                out[k] = int(v.split()[0])
    return out


def read_disk():
    out = {}
    with open("/proc/diskstats") as f:
        for line in f:
            p = line.split()
            name = p[2]
            if name.startswith("nvme") and "p" not in name[4:]:
                out[name] = [int(p[3]), int(p[5]), int(p[7]), int(p[9]), int(p[12])]  # rIO rsect wIO wsect io_ms
    return out


def read_net():
    out = {}
    with open("/proc/net/dev") as f:
        for line in f.readlines()[2:]:
            name, rest = line.split(":", 1)
            name = name.strip()
            if name == "lo":
                continue
            p = rest.split()
            out[name] = [int(p[0]), int(p[8])]
    return out


def busy(a, b):
    d = [y - x for x, y in zip(a, b)]
    tot = sum(d) or 1
    idle = d[3] + d[4]
    return 100.0 * (tot - idle) / tot, 100.0 * d[4] / tot, 100.0 * d[7] / tot


def sample_loop(name, out_dir, uploads: queue.Queue, interval=1.0, chunk_s=10, stop=None):
    os.makedirs(out_dir, exist_ok=True)
    prev = (read_stat(), read_disk(), read_net(), time.monotonic())
    t_next = time.monotonic() + interval
    chunk_start = int(time.time()) // chunk_s * chunk_s
    path = os.path.join(out_dir, f"{name}-{chunk_start}.jsonl")
    f = open(path, "a")
    while stop is None or not stop.is_set():
        time.sleep(max(0.0, t_next - time.monotonic()))
        t_next += interval
        now_wall = time.time()
        (cpus, procs), disk, net, mono = read_stat(), read_disk(), read_net(), time.monotonic()
        (pcpus, _), pdisk, pnet, pmono = prev
        dt = max(mono - pmono, 1e-6)
        tot, iow, steal = busy(pcpus["cpu"], cpus["cpu"])
        cores = [busy(pcpus[k], cpus[k])[0] for k in cpus if k != "cpu" and k in pcpus]
        rec = {"t": round(now_wall, 3), "host": name, "cpu_pct": round(tot, 2), "iowait_pct": round(iow, 2),
               "steal_pct": round(steal, 2), "cpu_max_core_pct": round(max(cores), 2) if cores else None,
               "procs_running": procs, "load1": float(open("/proc/loadavg").read().split()[0]), **{
                   f"mem_{k}_kb": v for k, v in read_mem().items()}}
        for dev, v in disk.items():
            if dev in pdisk:
                pv = pdisk[dev]
                rec[f"disk_{dev}_r_iops"] = round((v[0] - pv[0]) / dt, 1)
                rec[f"disk_{dev}_r_bps"] = round((v[1] - pv[1]) * 512 / dt)
                rec[f"disk_{dev}_w_iops"] = round((v[2] - pv[2]) / dt, 1)
                rec[f"disk_{dev}_w_bps"] = round((v[3] - pv[3]) * 512 / dt)
                rec[f"disk_{dev}_util_pct"] = round(min(100.0, (v[4] - pv[4]) / (dt * 10)), 1)
        for nic, v in net.items():
            if nic in pnet:
                rec[f"net_{nic}_rx_bps"] = round((v[0] - pnet[nic][0]) / dt)
                rec[f"net_{nic}_tx_bps"] = round((v[1] - pnet[nic][1]) / dt)
        prev = ((cpus, procs), disk, net, mono)
        cs = int(now_wall) // chunk_s * chunk_s
        if cs != chunk_start:
            f.close()
            uploads.put(path)
            chunk_start = cs
            path = os.path.join(out_dir, f"{name}-{chunk_start}.jsonl")
            f = open(path, "a")
        f.write(json.dumps(rec, separators=(",", ":")) + "\n")
        f.flush()
    f.close()
    uploads.put(path)


def uploader(uploads: queue.Queue, bucket, prefix, region, keep_s=2 * 86400):
    import boto3
    s3 = boto3.client("s3", region_name=region)
    while True:
        path = uploads.get()
        if path is None:
            return
        for i in range(5):
            try:
                s3.upload_file(path, bucket, f"{prefix}/{os.path.basename(path)}")
                break
            except Exception:
                time.sleep(2 * (i + 1))
        d = os.path.dirname(path)
        for fn in os.listdir(d):
            p = os.path.join(d, fn)
            try:
                if time.time() - os.path.getmtime(p) > keep_s:
                    os.remove(p)
            except OSError:
                pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--bucket")
    ap.add_argument("--prefix")
    ap.add_argument("--region", default="us-west-2")
    a = ap.parse_args()
    q: queue.Queue = queue.Queue()
    if a.bucket:
        threading.Thread(target=uploader, args=(q, a.bucket, a.prefix, a.region), daemon=True).start()
    sample_loop(a.name, a.out, q)


if __name__ == "__main__":
    main()
