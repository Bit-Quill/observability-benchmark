# Datasets for a campaign

A campaign reads its W1 tiers, pre-built bodies and samples from `--dataset-root` at the spec's prefixes. `up` copies
each one into the deployment's data bucket and checks every file against its `manifest.json` and the manifest
against the spec's pin; a mismatch stops `up`. The W2 tiers are not copied by `up`: they go straight into the data
bucket. [docs/operations.md](../../../docs/operations.md) section 7 has every command.

## What the published specs read

The prefixes are under `--dataset-root` (`<root>`), except the W2 tiers, which go in the deployment's data bucket.

| Prefix | What | Pin |
|---|---|---|
| `datasets/v5/XS/42/`, `datasets/v5/S/42/`, `datasets/v5/M/42/` | W1 tiers | `dataset.pins`, equal to the SHA-256 of `samples/v5/<tier>.manifest.json` |
| `datasets/v5/M/42/os-bulk-d273/` | tier M pre-built OS-OPT bodies | `dataset.prebuilt.M` |
| `<root>/samples/v3/XS-sortbug-repro/` | the G-15 sample | `dataset.samples` |
| `datasets/w2/v3/<tier>/42/` (in the data bucket) | W2 tiers | `dataset.w2_pins` |

Check a bucket, read-only: `python3 deploy/oneclick.py dataset-check --profile <profile> --spec
campaigns/p1-os39-np2.yaml --dataset-root s3://<dataset-bucket>/`. It exits 0 only when every dataset matches.

## Build the W1 tiers

Use a bucket that outlives the deployment (`deploy/datasets-bucket.sh --profile <profile> --region <region>`):
`down` deletes the deployment's own data bucket.

```bash
tools/regen/build-datasets.sh --bucket <dataset-bucket> --profile <profile> --tiers "XS S M" \
    > build.log 2>&1; echo rc=$?
```

It starts a temporary builder host (an `r8g.48xlarge` with 800 GB when M is in the list), generates and checks every
tier from the committed seed tables, uploads it with a `_VERIFIED` marker, builds M's pre-built bodies into
`datasets/v5/M/42/os-bulk/`, and removes the builder on every exit. About 70 minutes. It ends with `DATASETS=ok` only
when each manifest equals `samples/v5/<tier>.manifest.json`.

The spec reads the bodies from `os-bulk-d273/`. If the bodies' manifest SHA-256 the build prints equals the spec's
`dataset.prebuilt.M`, copy them there with `python -m obench.campaign.dscopy` (operations.md section 7.2). If it
differs, the spec cannot use them: tell the operator.

## Build the W2 tiers

On a host with enough disk (tier M: about 204 GB), with `pyarrow==18.1.0` and `numpy==2.1.3`, from `generator/`:
`obgen.cli w2-generate --tier <tier> --seed 42`, then `obgen.cli w2-check`, compare the manifest's SHA-256 with
`dataset.w2_pins`, and upload the directory to `s3://<data bucket>/datasets/w2/v3/<tier>/42/` (operations.md section
7.3).

## Data hygiene

Datasets come only from `generator/`. Never copy real logs, captures with host or account identity, or customer data
into a dataset bucket.
