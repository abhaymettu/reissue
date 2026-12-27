# Measured results

All numbers below come from deterministic local simulations on synthetic workloads using Python 3.11 and SQLite on a shared Linux worker (2 vCPU / 4 GiB). They measure policy selection, client integration LOC, draft reuse, and stale-action safety inside those workloads. They do not measure human adoption time, production I/O latency, external APIs, or model spend.

## 1. Policy selection in a 10,000-case ledger

In a synthetic 10,000-case workload ([matched.md](matched.md)), adding a storm waiver produced **136 total changes**: 70 repaired proposals and 66 cases with an unknown origin sent to review. Every edit matched an independent full-replay oracle on affected keys, owners, verdicts, reasons, and missing facts.

Replacing indexed candidate selection with a full scan inside the same SQLite ledger (4 alternating rounds, median wall time):

| Scope | Reissue | Full scan in same ledger | Scan / Reissue |
| --- | ---: | ---: | ---: |
| Seven narrow edits, after loading | 71.86 ms | 1,966.48 ms | 27.37× |
| Change affecting every case, alone | 510.67 ms | 451.43 ms | 0.88× |
| All eight edits, after loading | 591.00 ms | 2,422.50 ms | 4.10× |
| Initial load and all eight edits | 1,009.81 ms | 2,858.01 ms | 2.83× |

**Limit:** when a single edit touches nearly every pending case, index selection adds overhead (`0.88×` vs full scan). An in-memory dictionary index without SQLite durability, approval tokens, or history is faster still ([benchmark.md](benchmark.md), [replay.json](../benchmarks/results/replay.json)).

## 2. Multi-team adoption and cutover overhead (3 heterogeneous workflows)

To compare client integration code and runtime against an equally durable conventional rival, [experiments/multiteam/study.py](../experiments/multiteam/study.py) runs three distinct teams on one on-disk SQLite ledger (`1,200` open cases: `400` purchase approvals with `Range` thresholds and `StrEnum` fields, `400` multi-parcel shipment manifests, and `400` support refund tickets).

Both `reissue_auto` (`Adapter.bind`) and `rival_indexed_clean` share the exact same SQLite durability, range-diff and missing-fact candidate selection, stale-finish guards, and lightweight metadata queries. `rival_indexed_clean` uses hand-written per-team case extractors and explicit conditional dependency keys; `rival_whole_draft` shares those case extractors and caches only the final output per record.

Measured across 6 alternating rounds on commit `98ed0a1` (paired ratios of `reissue_auto / rival_indexed_clean`; only SQLite `approve()` runs in a single write transaction, while reported cutover timings include `preview()`, `approve()`, and post-cutover redrafting). A follow-up run after adding cross-worker stale-attachment verification (`9c14b65`) confirmed identical step counts (`906` / `866` / `2,042`) and `29` / `155` / `96` client LOC, with `1.62×` cutover CPU and `4.92×` cold-restart paired wall because `reissue_auto` verifies attached records against persisted SQLite facts on first draft after `attach()` while the rival does not:

| Metric | `reissue_auto` (`Adapter.bind`) | `rival_indexed_clean` | `rival_whole_draft` |
| --- | ---: | ---: | ---: |
| Client code for all 3 teams + `v2` upgrades | **29 LOC** | 155 LOC | 96 LOC *(61 extractor + 35 runner)* |
| Hand-written case extractors | **0** | 3 | 3 |
| Conditional dependency branches (counted in benchmark code) | **0** | 11 | 0 |
| Ongoing step executions (`live` + `cutover` + `v2`) | **906** | 866 | 2,042 |
| Observed stale drafts vs fresh oracle (round 0 + standalone check) | **0** | 0 | 0 |
| Ongoing wall time (median; paired ratio vs clean) | **836.83 ms** (`1.02×`) | 835.89 ms | 839.04 ms |
| 3-team policy cutover (238 changes, wall; paired ratio vs clean) | **38.25 ms** (`1.355×`) | 27.39 ms | 34.21 ms |
| 3-team policy cutover (CPU; paired ratio vs clean) | **32.96 ms** (`1.49×`) | 22.10 ms | 26.19 ms |
| Cold startup (1,200 cases, wall; paired ratio vs clean) | 167.62 ms (`1.46×`) | 113.13 ms | 108.67 ms |
| Cold worker restart (180 redrafts, wall; paired / ratio of medians) | 13.68 ms (`2.28×` / `2.38×`) | 5.75 ms | 5.58 ms |

## 3. Draft reuse through code revisions (`v1 -> v2 -> v3`)

In [experiments/draft_reuse/study.py](../experiments/draft_reuse/study.py), a 3-step shipment manifest pipeline (`packing -> customs -> manifest`) evolves across two code revisions (`v2` adds conditional EU/UK region and dual-use export license reads; `v3` retires `service_level` on enterprise orders) alongside a live policy cutover and on-disk worker restart.

On `600` international orders, `1,200` mixed orders, and `600` cheap domestic orders (commit `98ed0a1`, 6 alternating rounds; ratios of medians):

| Workload & phase | `reissue_auto` vs `rival_explicit_clean` (wall \| CPU) | `reissue_auto` vs `rival_whole_draft` (wall \| CPU) |
| --- | ---: | ---: |
| Heavy international (600): policy cutover (120 changes) | `1.37×` \| `1.46×` | **`0.95×` \| `0.96×`** |
| Mixed (1,200): policy cutover (360 changes) | `1.37×` \| `1.45×` | **`0.97×` \| `0.99×`** |
| Mixed (1,200): ongoing total (`v1` + cutover + `v2` + `v3`) | `1.05×` \| `1.25×` | `1.00×` \| `1.16×` |
| Mixed (1,200): cold worker restart (200 redrafts) | `1.35×` \| `1.35×` *(paired `1.32×`)* | `1.43×` \| `1.43×` |
| Cheap domestic (600): policy cutover (100 changes) | `1.28×` \| `1.35×` | `1.07×` \| `1.13×` |
| Cheap domestic (600): ongoing total | `1.01×` \| `1.20×` | `1.03×` \| `1.15×` |

Separate omission probes on 300 mixed orders confirm the maintenance hazard of manual dependency keys: omitting new `v2` conditional reads leaves **78 / 300 (26%) silent stale manifests** even after a clean deploy flush, and missing a deploy version bump leaves **210 / 300 (70%) stale manifests**.

## Where automatic tracking loses

- **Cheap 3-step formatting:** on domestic 1–2 parcel orders where `customs` takes a fast path and total work is tens of microseconds, whole-draft recomputation is faster (`1.03×` ongoing wall / `1.15×` ongoing CPU advantage) and avoids maintaining per-step dependency keys.
- **Cold startup and cold restart:** on `98ed0a1`, initial `facts_from` reflection and read-trace recording cost `1.46×` paired on cold load and `1.35×–2.38×` by ratio of medians across mixed, international, domestic, and 3-team workloads (`1.32×` paired on mixed; `2.28×` paired on 3-team, rising to `4.92×` paired on `9c14b65` once `Adapter` verifies attached records against persisted SQLite facts on first draft after `attach()`).
- **Function-swap granularity:** replacing a step function on deploy conservatively reruns that step once for open cases even if only one branch inside the function changed (`906` vs `866` ongoing steps in the 3-team benchmark).
- **Single-workflow cutover CPU ceiling:** if a team has fixed sub-millisecond pure-Python steps and is willing to write and test duplicated conditional key functions, a hand-tuned explicit-dependency runner retains a `1.35×–1.46×` cutover CPU edge on the single-workflow benchmark (`1.49×` on the 3-team benchmark).

## Reproduce

```sh
python3 -m unittest discover -v
python3 -m benchmarks.matched --cases 10000 --rounds 4
python3 -m experiments.multiteam.study --per-team 400 --rounds 6
python3 -m experiments.draft_reuse.study --mixed-count 1200 --subset-count 600 --rounds 6
```
