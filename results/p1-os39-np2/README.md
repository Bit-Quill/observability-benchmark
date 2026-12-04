# p1-os39-np2: combined summary of W1 and W2

[rr-p1-os39-np2-np2-w2-combined-summary.html](rr-p1-os39-np2-np2-w2-combined-summary.html) is the published results
page. It is one self-contained HTML file: open it in a browser. It shows every scored query of both workloads in every
run, with intervals, verdicts, storage, load, errors, exclusions and the method.

## What produced it

| Campaign | Workload | Jobs (report group) |
|---|---|---|
| [`p1-os39-np2`](../../campaigns/p1-os39-np2.yaml) | W1, OpenTelemetry logs and spans | `p1-np2-xs` (XS), `p1-np2-s-a` (S-A), `p1-np2-s-b` (S-B), `p1-np2-m-a` (M-A), `p1-np2-m-b` (M-B) |
| [`p1-os39-np2-w2`](../../campaigns/p1-os39-np2-w2.yaml) | W2, one container-log table | `p1-np2-w2-xs` (XS), `p1-np2-w2-s` (S), `p1-np2-w2-m` (M) |

- Systems: OpenSearch 3.9.0 with the Optimized engine (service software `OpenSearch_3_9_R20261119-P2`) against
  ClickHouse 26.10.5.57, in eu-west-1, on 8 stacks of topology `headline-v2-euw1` in one AZ ID. All OpenSearch
  domains had the same tracked settings; the page's settings section lists them.
- Code: the runs used commit `b4831cb` (tag `p1-os39-np2`). The page was built from the code of the D-467 commit
  (tree `26f4596f2d076e596d3b8e32fd58f8779a28bdd9`) with `obench report --combined p1-os39-np2 p1-os39-np2-w2`,
  without `--live`: the stacks have since been loaded again for later runs, so a reading now would not be of these
  indexes. The copy built on 2026-11-28 with `--live` is in the repository history.
- Storage counts an OpenSearch index by its live segments and a ClickHouse table by its active parts (D-467). The
  W1 M-A and M-B spans indexes had a larger store when they were read, because it still held the files of segments
  a merge had replaced; the page's storage section gives that store beside the live segments.
- The [test plan](../../docs/test-plan.md) describes the method; its section 13 gives the run matrix.

## How it was checked

`obench.report.combinedcheck` is a second implementation that shares no code with the page generator. It recomputed
every number on the page from the raw run records: 1,639 values, 0 differences. The page's method section states the
check with its time and the SHA-256 of every merged report it compared.

## How this copy differs from the generated page

The generated page is not masked. This copy was made from it with:

```
obench report --public-copy GENERATED.html rr-p1-os39-np2-np2-w2-combined-summary.html
```

The step replaces each data or Mission Control bucket name by `<bucket>`, each ARN by `<arn>` and each AWS endpoint
by `<endpoint>`. It refuses to write while an account id, ARN, AWS host, instance id, or IPv4 address other than a
version string is left. For this page it replaced one string, the data bucket in `s3://<bucket>/runs/`. Nothing else
differs, and the embedded data model is byte-identical.

| File | SHA-256 |
|---|---|
| generated page | `cded995cca21b29bc5db5d885f58a43abc695448f5e7481851800a80e9183010` |
| this copy | `1015809092e5b52349a0f8ed2d4f27baae5f94f333fbc13822dfecb1c819b1bc` |

## Regenerate it

Run this on the controller that ran the campaigns. The raw records stay in its data bucket.

```
obench report --combined p1-os39-np2 p1-os39-np2-w2 --bindings /opt/obench-campaign/bindings.yaml --out DIR --live
```

`--live` reads every stack again, read-only, and shows that reading beside the runs' own. Without it, the page holds
only the runs' records. In Mission Control, tick both campaigns in the Compare view and press
**Build combined summary**; the page is published on both campaigns' rows. Then make the repository copy with
`--public-copy`, as above. A rebuild gives the same numbers. Only the build time and, with `--live`, the new reading
change.
