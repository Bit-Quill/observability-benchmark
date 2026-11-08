# SPDX-License-Identifier: Apache-2.0
"""Host-side S3/IMDS helper for bootstrap.sh (system python3 + python3-boto3; RUN, BUCKET, REGION from the env).

  get KEY DEST | put SRC KEY | wait-env DEST TIMEOUT_S | myname ENV | mydns ENV | secret | report FACTS_JSON
"""
import json
import os
import sys
import time
import urllib.request

import boto3

RUN, BUCKET, REGION = os.environ["RUN"], os.environ["BUCKET"], os.environ.get("REGION", "us-west-2")


def imds(path):
    tok = urllib.request.urlopen(urllib.request.Request(
        "http://169.254.169.254/latest/api/token", method="PUT",
        headers={"X-aws-ec2-metadata-token-ttl-seconds": "300"}), timeout=5).read().decode()
    return urllib.request.urlopen(urllib.request.Request(
        "http://169.254.169.254/latest/meta-data/" + path, headers={"X-aws-ec2-metadata-token": tok}),
        timeout=5).read().decode()


def me(env):
    iid = imds("instance-id")
    for h in env["ch"]["hosts"] + env["clients"]:
        if h["instance_id"] == iid:
            return h
    raise SystemExit(f"instance {iid} not in env.json")


def main():
    s3 = boto3.client("s3", region_name=REGION)
    cmd = sys.argv[1]
    if cmd == "get":
        for i in range(30):
            try:
                s3.download_file(BUCKET, sys.argv[2], sys.argv[3])
                return
            except Exception as e:  # role propagation, eventual consistency
                err = e
                time.sleep(5)
        raise SystemExit(f"get {sys.argv[2]}: {err}")
    if cmd == "put":
        s3.upload_file(sys.argv[2], BUCKET, sys.argv[3])
    elif cmd == "wait-env":
        dest, end = sys.argv[2], time.time() + int(sys.argv[3])
        while time.time() < end:
            try:
                s3.download_file(BUCKET, f"runs/{RUN}/env.json", dest)
                env = json.load(open(dest))
                hosts = env["ch"]["hosts"] + env["clients"]
                if hosts and all(h.get("private_dns") for h in hosts):
                    me(env)
                    return
            except Exception as e:
                print("waiting for env.json:", str(e)[:200], file=sys.stderr)
            time.sleep(10)
        raise SystemExit("env.json with host list not found in time")
    elif cmd == "myname":
        print(me(json.load(open(sys.argv[2])))["name"])
    elif cmd == "mydns":
        print(me(json.load(open(sys.argv[2])))["private_dns"])
    elif cmd == "secret":
        env = json.load(open("/opt/obench/env.json"))
        sm = boto3.client("secretsmanager", region_name=REGION)
        sys.stdout.write(sm.get_secret_value(SecretId=env["ch"]["secret_arn"])["SecretString"].strip())
    elif cmd == "report":
        facts = json.load(open(sys.argv[2]))
        name = facts.get("name") or "unknown"
        s3.put_object(Bucket=BUCKET, Key=f"runs/{RUN}/bootstrap/{name}.json", Body=json.dumps(facts, indent=1).encode())
    else:
        raise SystemExit(f"unknown command {cmd}")


if __name__ == "__main__":
    main()
