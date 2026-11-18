# Datasets for a campaign

A campaign reads its tiers from `--dataset-root` at the spec's paths (`dataset.tiers` in the spec, for `smoke-v1`
`datasets/v4/S/42` and `datasets/v4/XS/42`, D-123). `up` copies each tier into the campaign's data bucket and checks every
file against the tier's `manifest.json` and the manifest hash against the spec's pin; a mismatch stops `up` at
`[4/7]`. The spec's `samples` (the G-15 template re-test sample) are copied the same way, from their `source`.

## Use an existing dataset bucket

Any bucket you can read that holds the tiers at those paths, with the manifests whose SHA-256 the spec pins. Keep it
outside the campaign: `down` deletes the campaign's own data bucket (`obench-data-<campaign-id>-<account>`), so that
bucket cannot be the `--dataset-root` of a later campaign.

## Build tiers XS and S on a temporary host

The scrubbed seed tables are committed (`generator/seed/v3/u200/`), so nothing else is needed. The build runs on a
temporary builder host, not on the workstation, and one command does all of it. The dataset bucket must exist first;
the builder's role may use the named bucket only.

```bash
# on the workstation (or the controller), from the repository root
tools/regen/build-datasets.sh --bucket <dataset-bucket> --profile <profile>        # --tiers "XS S" is the default
```

It starts an `r8g.8xlarge` builder with 150 GB (`tools/regen/builder.py up`, SSH only from this host's address, read from
`https://checkip.amazonaws.com` unless `--ssh-from` is given), copies the tracked tree to it, runs
`tools/regen/boot.sh` and `SEED=repo regen.sh`, prints the progress, copies the logs to
`~/.obench/datasets-<name>/logs/` and removes the builder (`builder.py down`, verified gone) on every exit, also on a
failure; `--keep` keeps it. `regen.sh` generates and checks each tier (`obgen check`, invariants I-1 to I-6), uploads
it to `s3://<dataset-bucket>/datasets/v4/<tier>/42/` (XS and S; M to `datasets/v3/M/42/`, D-123), verifies every upload against its manifest, writes the G-15
sample to `s3://<dataset-bucket>/samples/v3/XS-sortbug-repro/` and `_VERIFIED` per dataset. The script ends with
`DATASETS=ok` only when each built manifest equals the repository's (XS.manifest.json and S.manifest.json under
samples/v4, once committed, and `samples/M.manifest.json`), the hash the campaign specs pin. A tier built for the
first time ends with `DATASETS=new`: its manifest, pools and check are copied to samples/v4 for commit and the spec
pins are printed; the specs carry `unbuilt` until they are pasted, and `up` refuses such a spec. XS (10M rows per signal)
and S (100M) take about 20 to 30 minutes. `--help` lists every
option.

## Tier M

`--tiers "XS S M"` builds all three on an `r8g.48xlarge` with 800 GB (64+ vCPU and about 140 GB of disk are needed),
plus M's pre-built OS-OPT bulk bodies, which the headline specs pin in `dataset.prebuilt` (`--no-prebuilt` skips
them). [docs/data-generation.md](../../../docs/data-generation.md) section 10 has the details.
