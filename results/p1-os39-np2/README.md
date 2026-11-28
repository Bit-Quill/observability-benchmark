# p1-os39-np2: combined summary of W1 and W2

[rr-p1-os39-np2-np2-w2-combined-summary.html](rr-p1-os39-np2-np2-w2-combined-summary.html) is the combined summary
page of two campaigns, built from their raw unit records with `obench report --combined` (D-406, D-408). It is a
self-contained HTML file: open it in a browser.

| Campaign | Workload | Jobs (stack) |
|---|---|---|
| `p1-os39-np2` | W1, OpenTelemetry logs and spans | `p1-np2-xs` (XA), `p1-np2-s-a` (SA), `p1-np2-s-b` (SB), `p1-np2-m-a` (MA), `p1-np2-m-b` (MB) |
| `p1-os39-np2-w2` | W2, one container-log table | `p1-np2-w2-xs` (WX), `p1-np2-w2-s` (WS), `p1-np2-w2-m` (WM) |

- **Systems:** OpenSearch 3.9.0 with the Optimized engine against ClickHouse 26.10.5.57, eu-west-1. Every
  OpenSearch domain had the same settings (the page's Settings section lists them).
- **Code:** the runs used `22e7460`. The page was built by the generator at `67daa67`.
- **Check:** `obench.report.combinedcheck` recomputed every number on the page from the raw records: 1,727 values,
  0 differences (the page's Method section states it with its time).

## What differs from the generated page

The generated page is not masked. This copy was made from it with

```
obench report --public-copy GENERATED.html rr-p1-os39-np2-np2-w2-combined-summary.html
```

which replaces each data or Mission Control bucket name by `<bucket>`, each ARN by `<arn>` and each AWS endpoint
by `<endpoint>`, and refuses to write while an account id, ARN, AWS host, instance id or IPv4 address other than a
version string is left (D-409). For this page it replaced one string, the data bucket in
`s3://<bucket>/runs/`; nothing else differs, and the embedded data model is byte-identical.

| File | SHA-256 |
|---|---|
| generated page | `b31d8163f593433a579f2d45801729118ed46999331d4aae26862cde29c87ceb` |
| this copy | `ff76d37ae56ccf32bf9d51629bb93bb838da14d9efe31ddfa77073ce39f2e77b` |

## Regenerate it

On the controller that ran the campaigns (the raw records stay in its data bucket):

```
obench report --combined p1-os39-np2 p1-os39-np2-w2 --bindings /opt/obench-campaign/bindings.yaml --out DIR --live
```

`--live` re-reads every stack read-only and shows the re-read beside the runs' own readings; without it the page
holds only the runs' records. From Mission Control: in the Compare view tick both campaigns and press
**Build combined summary** (D-407); the page is published on both campaigns' rows. Then make the repository copy
with `--public-copy` as above. A rebuild gives the same numbers; the build time and, with `--live`, the re-read
change.
