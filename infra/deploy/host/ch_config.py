# SPDX-License-Identifier: Apache-2.0
"""Write the ClickHouse server overrides for one node: listen addresses, HTTPS with the per-run certificate, the
3-shard cluster without replication, and the benchmark user. Release defaults are kept for everything else.

  python3 ch_config.py ENV_JSON NODE_NAME PASSWORD_FILE /etc/clickhouse-server
"""
import hashlib
import json
import sys
from pathlib import Path
from xml.sax.saxutils import escape

# The server-configuration keys the override file below sets, as dotted paths of its XML elements (the names
# system.server_settings gives them). A changed server setting whose name is one of these, or lies below one, comes
# from this file; any other changed one from the release package's own files or from the server itself (D-268).
# tests/eng/test_env_deploy.py checks the list against render().
OVERRIDE_KEYS = ("listen_host", "https_port", "openSSL.server", "remote_servers", "macros")


def from_override(name: str) -> bool:
    """True when the server setting `name` is set by the override file render() writes."""
    return any(name == k or name.startswith(k + ".") for k in OVERRIDE_KEYS)


def render(env, name, password):
    ch = env["ch"]
    me = next(h for h in ch["hosts"] if h["name"] == name)
    shards = "".join(
        f"<shard><replica><host>{escape(h['private_dns'])}</host><port>{ch['tcp_port']}</port>"
        f"<user>{escape(ch['user'])}</user><password>{escape(password)}</password></replica></shard>"
        for h in ch["hosts"])
    tls = "/etc/clickhouse-server/tls"
    config = f"""<clickhouse>
  <listen_host>::1</listen_host>
  <listen_host>127.0.0.1</listen_host>
  <listen_host>{escape(me['private_ip'])}</listen_host>
  <https_port>{ch['https_port']}</https_port>
  <openSSL>
    <server>
      <certificateFile>{tls}/server.crt</certificateFile>
      <privateKeyFile>{tls}/server.key</privateKeyFile>
      <verificationMode>none</verificationMode>
      <loadDefaultCAFile>false</loadDefaultCAFile>
      <cacheSessions>true</cacheSessions>
      <disableProtocols>sslv2,sslv3,tlsv1,tlsv1_1</disableProtocols>
      <preferServerCiphers>true</preferServerCiphers>
    </server>
  </openSSL>
  <remote_servers>
    <{ch['cluster']}>{shards}</{ch['cluster']}>
  </remote_servers>
  <macros><shard>{escape(name)}</shard></macros>
</clickhouse>
"""
    users = f"""<clickhouse>
  <users>
    <default>
      <networks replace="replace"><ip>::1</ip><ip>127.0.0.1</ip></networks>
    </default>
    <{ch['user']}>
      <password_sha256_hex>{hashlib.sha256(password.encode()).hexdigest()}</password_sha256_hex>
      <networks><ip>::/0</ip></networks>
      <profile>default</profile>
      <quota>default</quota>
      <access_management>1</access_management>
    </{ch['user']}>
  </users>
</clickhouse>
"""
    return config, users


def main():
    env = json.load(open(sys.argv[1]))
    password = open(sys.argv[3]).read().strip()
    base = Path(sys.argv[4])
    config, users = render(env, sys.argv[2], password)
    (base / "config.d" / "obench.xml").write_text(config)
    (base / "users.d" / "obench.xml").write_text(users)
    for p in (base / "config.d" / "obench.xml", base / "users.d" / "obench.xml"):
        p.chmod(0o640)


if __name__ == "__main__":
    main()
