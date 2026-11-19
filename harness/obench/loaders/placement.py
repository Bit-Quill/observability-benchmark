# SPDX-License-Identifier: Apache-2.0
"""What the loaders of every system place where (no third-party imports, so the report tools can read it).

  LOG_PLACED     the generator's own log columns -> the attribute key they are written under (OS-OPT
                 `attributes.<key>`, ClickHouse `LogAttributes['<key>']`), each only when not empty; none since
                 D-161: the logs hold the captured attribute maps only
  DROP_LOG_KEYS  log attribute keys dropped on every system (D-142): `context` holds a JSON string whose one key is
                 also captured as `context.total`, and in OpenSearch a leaf `attributes.context` cannot sit beside the
                 object `attributes.context.total`
"""
LOG_PLACED = ()
# not placed on any system: the generator's session id (logs and spans; `session.id` is an opt-in OpenTelemetry
# attribute, so only a captured value is kept), its separate span HTTP route (the captured span attribute
# `http.route` is the route), its log `logtype` and `http_status` (no captured record carries them; access lines
# hold both in the body text, D-160) and its log user id (the captured logs use `userId` and `user_id`, D-161)
NOT_LOADED = ("session_id", "http_route", "logtype", "http_status", "user_id")
DROP_LOG_KEYS = ("context",)
