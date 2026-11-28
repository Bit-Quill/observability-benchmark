# Third-party software and materials

"Bundled" = copied into this repository. "Dependency" = installed at run time from its official source, not
redistributed. "Tool" = used on hosts during runs, not part of the repository. Versions are the proposal; exact
versions are pinned in lock files when the harness lands.

| Item | Version | Licence | How used | Bundled? |
|---|---|---|---|---|
| Amazon OpenSearch Service (Optimized engine) | OpenSearch_3.7 | AWS service | system under test | no |
| OpenSearch Benchmark | 2.x (optional cross-check) | Apache-2.0 | optional driver cross-check | no |
| ClickHouse | v26.10.2.103-stable, official arm64 tgz | Apache-2.0 | system under test | no |
| `clickhouse-client` (from the same release) | same | Apache-2.0 | admin commands on CH hosts | no |
| OpenTelemetry Demo (Astronomy Shop) incl. its Locust load generator config | 3.1.0 | Apache-2.0 | seed capture only | no |
| OpenTelemetry Collector Contrib (collector image, `file` exporter) | as shipped with the Demo | Apache-2.0 | seed capture | no |
| OpenTelemetry Collector ClickHouse exporter table templates | opentelemetry-collector-contrib v0.159.0 (the release Demo 3.1.0 ships), `exporter/clickhouseexporter/internal/sqltemplates/logs_table.sql` and `traces_table.sql` | Apache-2.0 (Copyright The OpenTelemetry Authors) | the ClickHouse exporter schema (D-134), with the template parameters filled as the exporter fills them, the text-index form of ClickHouse >= 26.2 | verbatim templates (`schemas/clickhouse/exporter/`, with source, tag, licence and sha256 in each file's header; attribution in NOTICE) |
| ClickStack (HyperDX) table schema: `docker/otel-collector/schema/seed/00002_otel_logs.sql` and `00005_otel_traces.sql` | github.com/hyperdxio/hyperdx commit 661a5a1394061a8efbb69989f1642a618c4b37c3 | MIT (Copyright (c) 2023 DeploySentinel, Inc.) | the ClickHouse ClickStack schema (D-135); HyperDX's query rendering (`packages/common-utils/src/core/renderChartConfig.ts`, `metadata.ts`, `queryParser.ts`) read for the ClickStack texts, not copied | verbatim DDL (`schemas/clickhouse/clickstack/`, with its source, commit and licence in each file's header) |
| AWS OTel index templates for the Optimized engine | Developer Guide, read 2026-11-06 | AWS documentation | OS T0 schema derived from them | derived JSON |
| Locust | as pinned by the Demo | MIT | load generator in the Demo | no |
| Python | 3.12 | PSF-2.0 | harness, generator | no |
| pyarrow | pinned (e.g. 18.x) | Apache-2.0 | Parquet read/write | no |
| numpy | 2.x | BSD-3-Clause | statistics, generator | no |
| PyYAML | 6.x | MIT | catalog files | no |
| requests or httpx | pinned | Apache-2.0 / BSD-3-Clause | HTTP driver | no |
| botocore / boto3 | pinned | Apache-2.0 | AWS API, SigV4 signing | no |
| AWS CDK (Python), constructs | v2 | Apache-2.0 | infrastructure | no |
| fio | distro package | GPL-2.0 | storage baseline on CH hosts | no (tool) |
| iperf3 | distro package | BSD-3-Clause | network baseline | no (tool) |
| sysbench | distro package | GPL-2.0 | CPU baseline | no (tool) |
| chrony | distro package | GPL-2.0 | clock sync | no (tool) |
| Ubuntu 24.04 LTS AMI | latest arm64 | various (Canonical) | host OS for CH and clients | no |
| Mermaid (rendered by GitHub) | n/a | MIT | diagrams in Markdown | no |
| D3 (`d3.min.js`) | 7.9.0, from the npm package `d3` | ISC (Copyright 2010-2023 Mike Bostock) | the charts of the combined summary page (D-406), inlined into the page and so into every page under `results/` | verbatim (`harness/obench/report/combined/assets/vendor/d3.min.js`, licence beside it) |
| IBM Plex Sans (latin 400 and 600, woff2) | from the npm package `@fontsource/ibm-plex-sans` 5.1.0 | SIL OFL 1.1 (Copyright 2018 IBM Corp.) | the text font of the combined summary page, inlined into the page and so into every page under `results/` | verbatim (`harness/obench/report/combined/assets/vendor/plex-*.woff2`, licence beside it) |

Not used: ClickBench data and queries, TextBench, OSB big5 corpus, any ClickHouse-hosted dataset, ClickHouse
Cloud, `clickhouse-connect` and other ClickHouse Inc. client libraries beyond the release's own `clickhouse-client`.

The run and campaign reports (`harness/obench/report/`) use no third-party assets: inline CSS and SVG, Python
standard library + PyYAML.
