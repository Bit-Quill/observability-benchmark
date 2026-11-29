# obgen: the benchmark data generator

`obgen` generates the benchmark datasets. For W1 it amplifies a short capture of the
[OpenTelemetry Demo](https://github.com/open-telemetry/opentelemetry-demo) into OpenTelemetry logs and spans of any
size. For W2 it generates one table of container log lines with no capture. The same inputs always give the same
bytes, whatever the number of workers. [docs/data-generation.md](../docs/data-generation.md) explains the model, the
schemas, the invariants and the tiers; this page says how to run it.

## Install

Use Python 3.10 or later. Byte identity with the published datasets needs the `pyarrow` and `numpy` versions that
their manifests record (18.1.0 and 2.1.3).

```
python3 -m venv venv
venv/bin/pip install 'pyarrow==18.1.0' 'numpy==2.1.3' pytest
cd generator
```

Run every command below from `generator/`. `python -m obgen.cli <command> --help` lists the options.

## Generate and check a W1 tier

The seed tables are committed with their checksums. `seed/v4/u200/` is the seed of the published tiers XS, S and M;
`seed/v3/` holds an older seed and the 50-user seed of the G-15 sample.

```
(cd seed/v4/u200 && sha256sum -c SHA256SUMS)
../venv/bin/python -m obgen.cli generate --seed-dir seed/v4/u200 --out ../out/S --tier S --seed 42 --workers 16
../venv/bin/python -m obgen.cli check --seed-dir seed/v4/u200 --dir ../out/S --workers 12
sha256sum ../out/S/manifest.json
```

`generate` writes Parquet files (ZSTD) in time order and `manifest.json`, which holds the SHA-256 of every file and
per-signal checksums. `check` reads the dataset again, verifies the manifest and the invariants, and writes
`pools.json` (the literal pools of the queries) and `check.json`. It caps `--workers` by the available memory. With
the pinned library versions, the SHA-256 of `manifest.json` equals that of `../samples/v5/<tier>.manifest.json`,
which is the published campaigns' pin.

| Tier | Logs and spans (each) | Rows per file |
|---|---|---|
| `XS` | 10 M | 1 M |
| `S` | 100 M | 1 M |
| `M` | 1 B | 10 M |
| `XS-sortbug-repro` | 100 k | 100 k |

Tier M needs a host with 64 or more vCPU and about 140 GB of disk. `XS-sortbug-repro` is the G-15 sample: generate it
from `seed/v3/u50`. The counts differ slightly from the targets, because every trace is emitted whole.

## Generate and check a W2 tier

```
../venv/bin/python -m obgen.cli w2-generate --out ../out/w2-S --tier S --seed 42 --workers 16
../venv/bin/python -m obgen.cli w2-check --dir ../out/w2-S --workers 16
```

The tiers are `XS` (1 M rows), `S` (100 M) and `M` (1 B). `w2-check` verifies the checksums and the row counts. It
also fails on any value that looks like a real environment identifier (a twelve-digit number, an instance id, a
cloud host name, an ARN, or an IPv4 address outside the reserved ranges that W2 uses).

## Build a new seed

You need a new seed only to change the capture. Run the demo with `infra/pilot/demo-capture.sh`, then:

```
../venv/bin/python -m obgen.cli scrub-capture --capture <capture dir> --out <scrubbed dir>
../venv/bin/python -m obgen.cli seed --capture <scrubbed dir> --out <seed dir>
```

`scrub-capture` replaces every value that describes the capture host (account, instance, host name, containers,
private addresses) with a placeholder
([data generation section 3.5](../docs/data-generation.md#35-capture-host-identity)). Store and seed only the
scrubbed copy.

## Tests

```
../venv/bin/python -m pytest -q
```

The tests use a synthetic capture and run in seconds. They cover determinism across worker counts, the scrub rules,
the attribute types and W2.

## Known gaps

Span links are not generated. Span events come from the seed.

## Build tiers into a bucket

`tools/regen/build-datasets.sh` builds tiers on a temporary host and uploads them with their checks
([data generation section 10](../docs/data-generation.md#10-regenerating-in-a-fresh-account)).
