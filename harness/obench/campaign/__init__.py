# SPDX-License-Identifier: Apache-2.0
"""Campaign engine: one central, restartable state machine that deploys stacks, runs plans on them through the
conductor, freezes the loader setting from a sweep, archives, tears down and reports status, without an operator.

    obench campaign run    --spec campaigns/headline-v1.yaml --bindings BINDINGS.yaml [--once]
    obench campaign status --bindings BINDINGS.yaml            print campaign-status.json
    obench campaign signal --bindings BINDINGS.yaml NAME       e.g. rounds-go (recorded in the state; read next poll)
    obench campaign plan   --spec campaigns/headline-v1.yaml   list jobs, dependencies and stacks
    obench campaign report --bindings BINDINGS.yaml [--force]  build the merged report again (campreport, D-113)

The spec (in the repository) holds jobs, dependencies, topology, plans, round indexes and where each job's loader
setting comes from. The bindings file (outside the repository) maps the spec's logical stacks and accounts to run
ids, AWS profiles, buckets, subnets and SSH source ranges.
"""
