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
- Code: the runs used commit `b4831cb` (tag `p1-os39-np2`). The page was built at commit `7a994b0` with
  `obench report --combined`.
- The [test plan](../../docs/test-plan.md) describes the method; its section 13 gives the run matrix.

## How it was checked

`obench.report.combinedcheck` is a second implementation that shares no code with the page generator. It recomputed
every number on the page from the raw run records: 1,727 values, 0 differences. The page's method section states the
check with its time and the SHA-256 of every merged report it compared.

## How this copy differs from the generated page

The generated page is not masked. This copy was made from it with:

```
obench report --public-copy GENERATED.html rr-p1-os39-np2-np2-w2-combined-summary.html
```

The step replaces each data or Mission Control bucket name by `<bucket>`, each ARN by `<arn>` and each AWS endpoint
by `<endpoint>`. It refuses to write while an account id, ARN, AWS host, instance id, or IPv4 address other than a
version string is left. For this page it replaced one string, the data bucket in `s3://<bucket>/runs/`. The page was
built before it carried the licence texts of the d3 script and the IBM Plex Sans font it inlines, so the step also
added them, at the end of the "Where the numbers come from" section, as a current build writes them (D-413). Nothing
else differs, and the embedded data model is byte-identical.

| File | SHA-256 |
|---|---|
| generated page | `b31d8163f593433a579f2d45801729118ed46999331d4aae26862cde29c87ceb` |
| this copy | `b8b8e6113f2dd392e720436e8e95701ce58983b77a0d110fb9137b7ebd48171a` |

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
