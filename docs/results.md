# Measuring a policy change

In a synthetic workload with 10,000 pending cases, the new storm waiver changed 70 proposed actions and sent 66 cases to review. None of the existing rule documents needed to change. The 136 cases included tickets with an unknown origin.

All eight edits matched a separately implemented full replay, including the affected keys, owner, prior and new verdicts, reasons and missing facts. Reissue evaluated 136 cases on preview and those 136 again under the approval lock for the insertion. These are **decisions evaluated**, excluding the index entries read to find them.

## How much does selection save?

In the [controlled comparison](matched.md), we replaced candidate selection with a scan of every pending row. Both paths ran the same interpreter inside the same kind of SQLite transaction, checked versions and wrote histories. Their final histories matched. The table gives median elapsed times across four rounds, alternating which implementation ran first.

| Scope | Reissue | Full scan in the same ledger | Scan time / Reissue time |
| --- | ---: | ---: | ---: |
| Seven narrow edits, after loading | 71.86 ms | 1,966.48 ms | 27.37× |
| Change affecting every case, alone | 510.67 ms | 451.43 ms | 0.88× |
| All eight edits, after loading | 591.00 ms | 2,422.50 ms | 4.10× |
| Initial load and all eight edits | 1,009.81 ms | 2,858.01 ms | 2.83× |

Selection avoided decoding and evaluating irrelevant proposals. Across the seven narrow edits the evaluator saw 2,276 cases including the approval pass, compared with 140,000 under the scan. A change touching every case removed that advantage and selection added overhead. [Raw measurements](../benchmarks/results/matched.json)

## Would an ordinary index suffice?

For speed alone, yes. A conventional in-memory workflow indexed by attributes was faster on every edit. It stored the same decisions in dictionaries, with a single evaluation pass and no transactional approval or durable history. This separate [three-round comparison](benchmark.md) used the same inputs. Times include preview and approval for Reissue. Each column is a median in milliseconds.

| Policy operation | Repair | Review | Evidence only | Reissue | Full replay | Indexed workflow |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Insert waiver | 70 | 66 | 0 | 15.95 | 31.88 | 3.28 |
| Move waiver | 176 | 38 | 0 | 23.70 | 26.05 | 2.05 |
| Allow exchanges | 128 | 0 | 0 | 10.16 | 31.38 | 0.77 |
| Add evidence | 0 | 0 | 128 | 11.27 | 30.27 | 0.75 |
| Introduce conflict | 0 | 128 | 0 | 13.11 | 30.07 | 0.91 |
| Retract exceptions | 128 | 0 | 0 | 9.82 | 25.81 | 0.63 |
| Let waiver expire | 210 | 0 | 0 | 12.45 | 21.11 | 1.06 |
| Change both defaults | 10,000 | 0 | 0 | 536.19 | 24.67 | 41.29 |

The ledger also cost more to initialize, about 496 ms versus 33 ms for the indexed workflow and 18 ms for full replay. Timing varied between runs. Compare columns within each run. [Raw measurements](../benchmarks/results/replay.json)

## What this establishes

The tests cover an explicit policy language with known case facts. A separate mutation test checks 24 edits interleaved with additions, corrections, transfers and completions. The airline and retail examples use deterministic code and demonstrate how to refresh the work that depends on a decision. The 10,000-case timing runs cover the policy ledger, excluding draft rendering, external services and model calls.

These are local engineering measurements on synthetic inputs, using Python 3.11.2 and in-memory SQLite on a shared Linux worker. They do not establish a tenfold end-to-end advantage over ordinary indexed workflows, production latency, lower model bills or reduced integration effort. The practical question is how much work an existing application needs to adopt the same approval, history and stale-action guarantees.
