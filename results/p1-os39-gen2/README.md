# p1-os39-gen2: combined summary of W1 and W2, four systems per stack

[rr-p1-os39-gen2-gen2-w2-combined-summary.html](rr-p1-os39-gen2-gen2-w2-combined-summary.html) is the results page.
It is one self-contained HTML file: open it in a browser. On every stack it compares four systems on the same data:
ClickHouse, OpenSearch on the Optimized engine (OS-OPT), and OpenSearch on the general engine on two instance types
(OS-GEN (or2.4xlarge) and OS-GEN (r8g.4xlarge)). It shows every scored query of both workloads with intervals,
verdicts, storage, load, answer checks, errors, exclusions, each domain's settings and the method.

## What produced it

| Campaign | Workload | Jobs per stack (report groups) |
|---|---|---|
| [`p1-os39-gen2`](../../campaigns/p1-os39-gen2.yaml) | W1, OpenTelemetry logs and spans | XS, S-A, S-B, M-A, M-B: job 1 `<stack>` (OS-OPT), job 2 `<stack>-GEN` (OS-GEN on or2.4xlarge), job 3 `<stack>-GEN8` (OS-GEN on r8g.4xlarge) |
| [`p1-os39-gen2-w2`](../../campaigns/p1-os39-gen2-w2.yaml) | W2, one container-log table | XS, S, M: the same three jobs |

- Each stack ran its three jobs one after the other on the same data. Job 1 loaded the stack's OS-OPT domain and
  ClickHouse and timed both; jobs 2 and 3 each loaded their own general-engine domain and timed it and ClickHouse
  again. All 24 jobs ended with every unit passed.
- Systems: OpenSearch 3.9.0 (service software `OpenSearch_3_9_R20261119-P2`) on 24 domains, each with 3 data nodes,
  3 × m7g.large.search dedicated masters and 1000 GB gp3 per data node: or2.4xlarge.search data nodes for OS-OPT and
  OS-GEN (or2.4xlarge), r8g.4xlarge.search for OS-GEN (r8g.4xlarge). ClickHouse 26.10.5.57 on 3 × r8g.4xlarge per
  stack. eu-west-1, 8 stacks of topology `headline-v2-euw1` in one AZ ID (euw1-az2).
- Loads: every OpenSearch load used 16 MB bulks and the index settings `index.translog.batch_append.max_size` 16mb,
  `index.translog.batch_append.max_operations` 50000 and `index.append_only.enabled` true; the OS-OPT indices also
  `index.routing.allocation.total_primary_shards_per_node` 2 (D-455, D-456). Every domain held
  `search.concurrent.max_slice_count` 16 (persistent) at the start of its timed tests; the benchmark sets no cluster
  setting, and the page's domain tables list every tracked setting of each domain.
- Code: the jobs ran on `bench/gen1` from commit `f0da5581` (D-456) to `6e7d7d56` (D-461), as the fixes the run found
  were installed; the commits between them change the reports, the Mission Control publisher and the row check's
  retry of a closed connection, not how a query is loaded or timed, and the client load code (code hash `04e1918f`)
  is the same in all of them. The page was built with `obench report --combined p1-os39-gen2 p1-os39-gen2-w2 --multi`
  from the code of the D-467 commit (tree `26f4596f2d076e596d3b8e32fd58f8779a28bdd9`).
- The [test plan](../../docs/test-plan.md) describes the method.

## How to read it

- Each verdict mark names the faster system: CH, OPT, GEN.or2 (OS-GEN on or2.4xlarge), GEN.r8g (OS-GEN on
  r8g.4xlarge), or = for no measurable difference.
- Every latency shown for one query or one pair is a P95; which system is faster, and "no measurable difference",
  are decided on the medians (D-441), and the page says both where they point different ways (D-459, D-460).
- On this page every pair with ClickHouse uses job 1's ClickHouse. Jobs 2 and 3 timed ClickHouse again on the same
  data; those timings give the run-to-run spread ("ClickHouse measured in every job") and are not used in any pair.
  The per-stack four-system reports compare each OpenSearch system with the ClickHouse of its own job, so their
  OS-GEN / ClickHouse figures can differ a little from this page's.
- Storage counts an OpenSearch index by its live segments and a ClickHouse table by its active parts (D-467). On
  some indexes the OpenSearch store was larger when it was read, because it still held the files of segments a
  merge had replaced; each stack's report gives that store beside the live segments.

## How it was checked

`obench.report.combined3check` is a second implementation that shares no code with the page generator. It recomputed
every number on the page from the raw run records: 34,324 values, 0 differences. The page's "Where the numbers come
from" section states the check with its time and the SHA-256 of every merged report it compared.

## How this copy differs from the generated page

The generated page is not masked. This copy was made from it with:

```
obench report --public-copy GENERATED.html rr-p1-os39-gen2-gen2-w2-combined-summary.html
```

The step replaces each data or Mission Control bucket name by `<bucket>`, each ARN by `<arn>` and each AWS endpoint
by `<endpoint>`. It refuses to write while an account id, ARN, AWS host, instance id, or IPv4 address other than a
version string is left. For this page it replaced one string, the data bucket in `s3://<bucket>/runs/`. Nothing else differs.

| File | SHA-256 |
|---|---|
| generated page | `345c01aa368e894dba88acbd6e039673068e0f876809d921b75326f5e041ae55` |
| this copy | `ef43b8341d456b2e1d8777a8150a5b0418ea6412522de955e86ff7224d976c7c` |

## Regenerate it

Run this on the controller that ran the campaigns. The raw records stay in its data bucket.

```
obench report --combined p1-os39-gen2 p1-os39-gen2-w2 --multi --bindings /opt/obench-campaign/bindings.yaml --out DIR
```

Then make the repository copy with `--public-copy`, as above. A rebuild gives the same numbers; only the build time
changes.

## The blog post's figures

[blog-figures.yaml](blog-figures.yaml) holds the figures of the blog post about this run: the stack (M-A), the 20
questions and their short labels, the names the post gives the systems, and the text of each figure.
`tools/figures/figures.py` draws them from this page, so every number comes from the page (decision D-468):

```
python -m pip install -r tools/figures/requirements.txt
python tools/figures/figures.py OUT
```

With no option it uses this page and this config, so it writes the figures the post shows. The post's images were
drawn with Arial; on a host without it the figures use DejaVu Sans, so the text runs a little wider. `--plain` draws
the data figures with this repository's labels (OS-OPT, OS-GEN (or2.4xlarge), ClickHouse) and the catalog titles
instead, in files named `*-plain.png`: they are not the post's figures.
