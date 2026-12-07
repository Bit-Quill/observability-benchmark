# Third-party software and materials

"Bundled" means copied into this repository. "Downloaded" means installed at run time from its official source and not
redistributed. "Tool" means a program installed on the hosts during runs. [NOTICE](../NOTICE) lists the bundled items
with their licences; the licence texts are beside the files.

## Bundled

| Item | Version | Licence | Where and why |
|---|---|---|---|
| ClickStack (HyperDX) table schema: `docker/otel-collector/schema/seed/00002_otel_logs.sql` and `00005_otel_traces.sql` | github.com/hyperdxio/hyperdx commit 661a5a1394061a8efbb69989f1642a618c4b37c3 | MIT (Copyright (c) 2023 DeploySentinel, Inc.) | `schemas/clickhouse/clickstack/`, verbatim, source, commit and licence in each file's header: the ClickHouse schema of the published runs. HyperDX's query rendering (`packages/common-utils/src/core/renderChartConfig.ts`, `metadata.ts`, `queryParser.ts`) was read for the ClickStack query texts, not copied |
| OpenTelemetry Collector ClickHouse exporter table templates: `exporter/clickhouseexporter/internal/sqltemplates/logs_table.sql` and `traces_table.sql` | opentelemetry-collector-contrib v0.159.0 | Apache-2.0 (Copyright The OpenTelemetry Authors) | `schemas/clickhouse/exporter/`, verbatim, with source, tag, licence and SHA-256 in each file's header: the exporter schema (system `ch`), not in the published runs |
| D3 (`d3.min.js`) | 7.9.0, npm package `d3` | ISC (Copyright 2010-2023 Mike Bostock) | `harness/obench/report/combined/assets/vendor/`: the charts of the combined summary page, inlined into that page and so into the pages under `results/` |
| IBM Plex Sans, latin 400 and 600 (woff2) | npm package `@fontsource/ibm-plex-sans` 5.1.0 | SIL OFL 1.1 (Copyright 2018 IBM Corp.) | the same folder: the text font of the combined summary page, inlined the same way |
| AWS OpenTelemetry index templates for the Optimized engine | Amazon OpenSearch Service Developer Guide, read 2026-11-06 | AWS documentation | `schemas/opensearch/otel-logs-template.json` and `otel-traces-template.json`: re-tested on every W1 run (G-15); the benchmark's own index bodies are derived from them |

The other reports and the live page use no third-party assets: inline CSS and SVG, the Python standard library and
PyYAML.

## Downloaded or used at run time

| Item | Version | Licence | How used |
|---|---|---|---|
| Amazon OpenSearch Service (Optimized engine) | `OpenSearch_3.9`, service software as pinned | AWS service | system under test |
| ClickHouse | `v26.10.5.57-stable`, official arm64 release, with its `clickhouse-client` | Apache-2.0 | system under test |
| OpenTelemetry Demo (Astronomy Shop), with its Locust load generator and OpenTelemetry Collector Contrib | 3.1.0 | Apache-2.0 (Locust: MIT) | seed capture only |
| Python | 3.12 (Ubuntu 24.04) | PSF-2.0 | harness, generator, Mission Control functions |
| PyYAML | 6.0.2 | MIT | catalog, plans, specs |
| pyarrow | 18.1.0 | Apache-2.0 | Parquet read and write |
| numpy | 2.1.3 | BSD-3-Clause | generator, statistics |
| requests | 2.32.3 | Apache-2.0 | HTTP |
| boto3, botocore | 1.35.99 | Apache-2.0 | AWS API, SigV4 signing |
| pytest | 8.3.4 | MIT | tests |
| Matplotlib, with its bundled DejaVu fonts | 3.10.7 | Matplotlib License (BSD-style); DejaVu: Bitstream Vera licence | `tools/figures`: the blog post's figures (D-468) |
| pytest-xdist, execnet | 3.8.0, 2.1.2 | MIT | parallel test runs |
| AWS CLI | v2 | Apache-2.0 | provisioning and deploy scripts |
| React, React DOM | 18.3.1 | MIT | Mission Control web app (bundled into the built app, not into the repository) |
| Cloudscape Design components and global styles | 3.0.1410, 1.0.72 | Apache-2.0 | Mission Control web app (the same) |
| DOMPurify | 3.5.1 | MPL-2.0 OR Apache-2.0 | Mission Control web app (the same): cleans the Compare view's HTML before it goes in the page |
| jsdom | 26.1.0 | MIT | Mission Control tests only: the browser DOM DOMPurify needs under Node |
| TypeScript, Vite, `@vitejs/plugin-react` | 5.6.3, 5.4.11, 4.3.4 | Apache-2.0, MIT, MIT | building the Mission Control app |
| Ubuntu Server 24.04 LTS AMI | latest arm64 | various (Canonical) | host OS of the ClickHouse hosts, clients, controller and builders |
| Mermaid (rendered by GitHub) | n/a | MIT | diagrams in the documents |

Versions with a number are the pins of `harness/pyproject.toml`, `infra/deploy/requirements.txt`,
`mission-control/package.json` and the published campaign specs. The generator accepts `pyarrow>=17` and
`numpy>=1.26`; byte identity needs the versions its manifests record ([data-generation.md](data-generation.md)
section 10).

## Tools on the hosts

Ubuntu packages installed by the host bootstrap (`infra/deploy/host/bootstrap.sh`): chrony (GPL-2.0, clock sync on the
Amazon Time Sync Service), fio (GPL-2.0, storage baseline), sysbench (GPL-2.0, CPU baseline), iperf3 (BSD-3-Clause,
network baseline), and the utilities sysstat (GPL-2.0), jq (MIT), zstd (BSD-3-Clause or GPL-2.0), xfsprogs
(GPL-2.0) and curl (curl licence). Docker builds the Mission Control app and runs the demo for the seed capture.

## Not used

ClickBench data and queries, any ClickHouse-hosted dataset, ClickHouse Cloud, and ClickHouse client libraries other
than the release's own `clickhouse-client`.
