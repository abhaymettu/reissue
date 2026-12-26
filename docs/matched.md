# What does selecting cases save inside the ledger?

Run the controlled comparison from the source checkout. The defaults are 10,000 pending cases and three rounds.

```sh
python3 -m benchmarks.matched --cases 10000 --rounds 3
```

Both paths run the [same eight edits](benchmark.md) on fresh in-memory SQLite ledgers. Each previews the policy and evaluates it again during approval. Both build the same indexes, check the same versions, record history and commit changed proposals. The only override is how candidate proposals reach the evaluator.

- `selected` uses the ledger's normal selection logic.
- `scan` streams every pending row directly from the work table. All cases in this workload are pending, so a sequential scan avoids index lookups and candidate sorting. It uses the ledger's row decoder inside each transaction. A separate cache of input objects would need its own checks for changes to facts, ownership and versions. Both paths retain the same ordering of reported changes for approval.

Every round checks each plan against the independent full interpreter, checks approved proposals including evidence and versions, and compares both histories. A mismatch fails the command. The JSON lists the method running first in each round. The order alternates by round, so an odd number gives one method an extra first run.

## Reading the timings

`setup` measures loading cases and evaluating the initial policy. Each row under `steps` measures preview and approval together, including any index probes and writes. `evaluations` counts both passes on edits and one on setup. `changes` counts distinct changed verdicts per edit. Input generation, opening and closing databases, independent replay, verification and reporting are outside the timers.

`wall_ms` and `cpu_ms` are median elapsed and process CPU milliseconds. Each aggregate under `totals` sums the measurements **within each round** before taking the median across rounds.

| Aggregate | Included work |
| --- | --- |
| `sparse` | First seven edits, through waiver expiry |
| `all` | All eight edits, including the broad change |
| `setup_and_all` | Initial load and all eight edits |

These timings isolate the cost of selecting and reading candidates with the rest of the ledger held fixed. The scan still pays to maintain the same indexes. A workflow designed solely for replay could omit them, cache cases, or publish in one pass. See the [independent in-memory comparisons](benchmark.md) for those alternatives. Timing differences here do not establish a production advantage or predict model costs.
