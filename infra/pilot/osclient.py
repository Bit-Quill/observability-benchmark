# SPDX-License-Identifier: Apache-2.0
"""Minimal SigV4 client for an Amazon OpenSearch Service domain (credentials from the EC2 instance profile)."""
import json
import os
import sys
import time

import boto3
import requests
from requests_aws4auth import AWS4Auth

REGION = os.environ.get("AWS_REGION", "us-west-2")
ENDPOINT = os.environ.get("OS_ENDPOINT", "")  # https://vpc-....es.amazonaws.com


class OS:
    def __init__(self, endpoint=ENDPOINT, region=REGION):
        if not endpoint:
            d = boto3.client("opensearch", region_name=region).describe_domain(
                DomainName=os.environ.get("OS_DOMAIN", "obench-pilot"))["DomainStatus"]
            endpoint = "https://" + d["Endpoints"]["vpc"]
        self.endpoint = endpoint.rstrip("/")
        self.region = region
        self.s = requests.Session()
        self._auth_at = 0
        self._auth()

    def _auth(self):
        c = boto3.Session().get_credentials().get_frozen_credentials()
        self.auth = AWS4Auth(c.access_key, c.secret_key, self.region, "es", session_token=c.token)
        self._auth_at = time.time()

    def req(self, method, path, body=None, ndjson=False, timeout=300, raw=False):
        if time.time() - self._auth_at > 600:
            self._auth()
        headers = {"Content-Type": "application/x-ndjson" if ndjson else "application/json"}
        data = body if isinstance(body, (bytes, str)) or body is None else json.dumps(body)
        r = self.s.request(method, self.endpoint + path, data=data, headers=headers, auth=self.auth, timeout=timeout)
        if raw:
            return r
        try:
            j = r.json()
        except ValueError:
            j = {"_text": r.text}
        return r.status_code, j

    def ppl(self, q, timeout=300):
        t = time.time()
        code, j = self.req("POST", "/_plugins/_ppl", {"query": q}, timeout=timeout)
        return code, j, time.time() - t

    def sql(self, q, timeout=300):
        t = time.time()
        code, j = self.req("POST", "/_plugins/_sql", {"query": q}, timeout=timeout)
        return code, j, time.time() - t


if __name__ == "__main__":
    o = OS()
    m, p = sys.argv[1], sys.argv[2]
    b = sys.argv[3] if len(sys.argv) > 3 else None
    code, j = o.req(m, p, b)
    print(code)
    print(json.dumps(j, indent=1)[:200000])
