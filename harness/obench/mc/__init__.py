# SPDX-License-Identifier: Apache-2.0
"""Mission Control: read-only campaign dashboard data. `obench.mc.publish` turns the engine's files and the S3
archives into small JSON documents for the dashboard bucket; it never talks to the engine, a system under test or a
load client."""
