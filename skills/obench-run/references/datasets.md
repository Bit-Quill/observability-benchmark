# Datasets for a campaign

A campaign reads its tiers from `--dataset-root` at the spec's paths (`dataset.tiers` in the spec, for `smoke-v1`
`datasets/v3/S/42` and `datasets/v3/XS/42`). `up` copies each tier into the campaign's data bucket and checks every
file against the tier's `manifest.json` and the manifest hash against the spec's pin; a mismatch stops `up` at
`[4/7]`. The spec's `samples` (the G-15 template re-test sample) are copied the same way, from their `source`.

## Use an existing dataset bucket

Any bucket you can read that holds the tiers at those paths, with the manifests whose SHA-256 the spec pins. Keep it
outside the campaign: `down` deletes the campaign's own data bucket (`obench-data-<campaign-id>-<account>`), so that
bucket cannot be the `--dataset-root` of a later campaign.

## Build tiers XS and S on a temporary host

The scrubbed seed tables are committed (`generator/seed/v3/u200/`), so nothing else is needed. XS and S generate in
under a minute with 8 workers. Run it on a temporary builder host, not on the workstation. The dataset bucket must
exist first; `builder.py` grants its role access to the named buckets only and does not create them.

```bash
# on the workstation, from the repository root (a venv with boto3 is enough)
<venv>/bin/python tools/regen/builder.py up --name <name> --subnet <subnet> --type c7g.2xlarge --root-gb 60 \
    --ttl <UTC time> --state <dir> --bucket <dataset-bucket> --ssh-from <your-ip>/32 --profile <profile>
```

`--ssh-from` is required when `builder.py` does not run on an EC2 host in that account (it stops and says so).
`<dir>/builder.json` records the instance id; the key is `<dir>/obench-<name>.pem` and the login user is `ubuntu`.
`builder.py ip --state <dir>` prints the private address; from outside the VPC read the public one with
`aws ec2 describe-instances --instance-ids <instance> --query 'Reservations[0].Instances[0].PublicIpAddress'
--output text --profile <profile>`.

On the builder (copy the checkout to `~/obench` first, for example `git archive HEAD | ssh ... 'mkdir -p obench &&
tar -x -C obench'`):

```bash
bash ~/obench/tools/regen/boot.sh          # OS packages, AWS CLI, a venv with the generator versions
cd ~/obench && SEED=repo TIERS="XS S" nohup bash tools/regen/regen.sh <dataset-bucket> - 8 > /dev/null 2>&1 &
cat ~/regen/regen.done                     # EXIT=0 when done, EXIT=<step> on failure; log ~/regen/regen.log
```

The second argument of `regen.sh` (a bucket of stored captures) is unused with `SEED=repo`: pass `-`. The script
generates and checks each tier (`obgen check`, invariants I-1 to I-6), uploads it to
`s3://<dataset-bucket>/datasets/v3/<tier>/42/`, verifies every upload against its manifest, writes the G-15 sample
to `s3://<dataset-bucket>/samples/v3/XS-sortbug-repro/` and writes `_VERIFIED` per dataset. Compare the generated
manifests with the repository's (`samples/xs/manifest.json`, `samples/S.manifest.json`). Byte identity needs the `pyarrow` and `numpy`
versions recorded in the manifest (`boot.sh` pins `pyarrow`, not `numpy`); with other versions the file hashes, and so
the manifest hash the spec pins, differ while the row counts and checksums stay equal
([docs/operations.md](../../../docs/operations.md) section 7).

Then remove the builder; it fails unless every resource is verified gone:

```bash
<venv>/bin/python tools/regen/builder.py down --state <dir> --profile <profile>
```

## Tier M

Needs a 64+ vCPU host with about 140 GB of disk (the builder default `r8g.32xlarge`, `--root-gb 800`):
`SEED=repo PREBUILT=0 bash tools/regen/regen.sh <dataset-bucket> - <workers>` builds XS, S and M; `PREBUILT=1` also
builds M's pre-built OS-OPT bulk bodies. [docs/data-generation.md](../../../docs/data-generation.md) section 10 has the
details.
