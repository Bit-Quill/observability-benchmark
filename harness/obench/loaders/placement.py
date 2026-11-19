# SPDX-License-Identifier: Apache-2.0
"""What the loaders of every system place where (no third-party imports, so the report tools can read it).

  LOG_PLACED     the generator's own log columns -> the attribute key they are written under (OS-OPT
                 `attributes.<key>`, ClickHouse `LogAttributes['<key>']`), each only when not empty
  DROP_LOG_KEYS  log attribute keys dropped on every system (D-141): `context` holds a JSON string whose one key is
                 also captured as `context.total`, and in OpenSearch a leaf `attributes.context` cannot sit beside the
                 object `attributes.context.total`
"""
LOG_PLACED = (("logtype", "logtype"), ("http_status", "http_status"), ("session_id", "session.id"),
              ("user_id", "user.id"))
DROP_LOG_KEYS = ("context",)
