# OpenSearch Service and ClickHouse observability benchmark

This repository contains the benchmark machinery behind the [Amazon OpenSearch Service vs ClickHouse for Agentic Workloads](https://www.improving.com/thoughts/blog/amazon-opensearch-service-vs-clickhouse-for-agentic-workloads/) blog post. The benchmark compares Amazon OpenSearch Service, with its optimized and general-purpose engines, against open-source ClickHouse using logs and traces. Amazon Web Services (AWS) commissioned the study, and it was performed by Improving.

The blog post reports the findings, and summarizes some of the benchmarking process. This README is intended to augment the post, and provide full detail on the benchmark. The post's numbers and figures come from the run in [`results/p1-os39-gen2/`](results/p1-os39-gen2/).

## Names used in this repository

The blog post uses full names for some things that are abbreviated in the repository.

| In the blog post | In this repository |
|---|---|
| OpenSearch Service optimized engine (Amazon OpenSearch Service optimized for log analytics) | `OS-OPT` |
| OpenSearch Service Lucene engine (the service's general-purpose engine) | `OS-GEN (or2.4xlarge)` |
| Open-source ClickHouse | `CH` |
| The OpenTelemetry workload | `W1`, queries `Q1` to `Q44` |
| The 20 interactive queries | 20 of the `W1` queries, listed in [`blog-figures.yaml`](results/p1-os39-gen2/blog-figures.yaml) |
| The container-log workload | `W2`, queries `W1` to `W19` |
| 10 million, 100 million, and 1 billion logs, plus the same number of spans | tiers `XS`, `S`, and `M` of `W1` |
| 1 million, 100 million, and 1 billion container-log rows | tiers `XS`, `S`, and `M` of `W2` |
| First and second copy of the setup | stacks `A` and `B`: `S-A`, `S-B`, `M-A`, `M-B` |

The [glossary](docs/glossary.md) defines other helpful labels.

## What's in the repository

| Path | Content |
|---|---|
| [`generator/`](generator/) | the data generators and their seed data |
| [`schemas/`](schemas/) | the OpenSearch index definitions and the ClickHouse table definitions |
| [`queries/`](queries/) | engine-specific query text for both workloads|
| [`harness/`](harness/), [`plans/`](plans/), [`campaigns/`](campaigns/) | the code that runs the tests, the test plans, and the specs of the published run |
| [`deploy/`](deploy/), [`infra/`](infra/) | the scripts and templates that create the AWS resources |
| [`mission-control/`](mission-control/) | a dashboard for watching a run |
| [`results/`](results/) | the results of completed benchmark runs |
| [`docs/`](docs/) | the method, the workloads, the decisions, and the operator manual |
| [`tools/`](tools/), [`samples/`](samples/) | helper scripts and generated dataset manifests |
| [`skills/`](skills/), [`AGENTS.md`](AGENTS.md) | instructions for coding agents |

## Method

The blog post summarizes how the tests ran. The full detail is in these documents:

- The [test plan](docs/test-plan.md) covers the tests to be run, along with the systems, versions, and data to be used.
- [Workloads](docs/workloads.md) lists every query, its purpose, and its category.
- The [decision log](docs/decisions.md) records each decision we made during development with alternatives and reasons.

## Reproduce the run

Reproducing the published run may prove cost prohibitive due to the required AWS resources. Each run requires eight resource stacks, and each stack is charged for every hour it is running. A stack contains an OpenSearch Service domain, three ClickHouse nodes, and two load clients.

You will need an AWS account with an administrator profile, and enough EC2 vCPU quota for the stacks. [Operations, section 4.1](docs/operations.md#41-reproduce-the-published-run) gives the procedure to follow.

At a high level, the steps are:

1. Generate the datasets and upload them to an S3 bucket.
2. Run `deploy/up.sh` to deploy a controller, which creates the stacks and runs the OpenTelemetry workload.
3. Run `deploy/campaign-add.sh` to add the container-log workload to the existing controller.
4. Run `deploy/down.sh` to remove everything.

## License

The code is licensed under the Apache License 2.0, see [LICENSE](LICENSE). [NOTICE](NOTICE) and [third-party software](docs/third-party.md) list third-party material and its licenses.

[CONTRIBUTING.md](CONTRIBUTING.md) describes how to propose a change.
