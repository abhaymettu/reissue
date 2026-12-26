# Replaying pending work

From the repository root, run the offline comparison with Python 3.11 or later.

```sh
python3 -m benchmarks.replay --cases 10000 --rounds 3
```

The command writes JSON to stdout and exits with an error on a mismatch. The defaults are 10,000 cases and one round. Each round starts from fresh in-memory state. Input generation is deterministic. There are no model calls or external actions.

## What changes

Two agents each handle airline cancellations and retail exchanges. Every eight cases contain six cancellations and two exchanges. Some flights lack an origin. The operational day controls when rules are active, independently of travel or purchase dates.

1. Insert a storm waiver for basic fares departing A00 on January 10–12. Unknown origins can require review.
2. Move the same rule to A01 and extend it through January 14. The old airport loses its waiver. Some unknown cases still need exactly the same review.
3. Accept online exchanges for one product.
4. Add a supplier rule supporting the same outcome. Only the evidence changes.
5. Reverse the supplier rule. Tied rules now disagree.
6. Remove both retail exceptions.
7. Advance the operational day past the waiver deadline, keeping the policy text fixed.
8. Replace both default outcomes so every pending case changes.

## What the comparison checks

**Full replay** evaluates every case from the new policy on each edit. Its separate interpreter descends priority tiers until a known match rules out lower tiers. It retains possible matches with missing facts at that tier or higher. It shares the input and verdict data classes with Reissue and never calls `decide`.

**Indexed workflow** uses the same independent interpreter. It maintains sets of case keys by kind and fact value, including missing values. On each edit it takes the union of the old and new scopes of changed active rules, intersecting condition sets and filtering dates. A field missing everywhere leaves all cases of that kind eligible. The workflow has the same rule snapshots and case facts as Reissue.

**Reissue** runs `preview` and `approve` on an in-memory SQLite ledger. Each plan must agree with full replay on every changed key, owner, previous and proposed verdict, and effect. Duplicate changes fail. After approval the benchmark checks the published rules and day, every pending case and every stored verdict. It also checks the indexed workflow’s changes and resulting state against full replay. These checks run in every round.

## Reading the output

- `repair` counts changes to an actionable outcome, including exits from review. `review` counts entries into review. Their sum is `outcome_changes`. `evidence` counts changed verdict details with the same outcome. `owners` includes all three effects.
- `candidates` counts cases evaluated per pass. `unchanged_candidates` counts those whose entire verdict stayed the same. Add `preview` and `approve` for Reissue’s complete evaluation count. Approval evaluates candidates again under a write lock. The two in-memory baselines each publish their prepared changes in one pass.
- `wall_ms` and `cpu_ms` give median elapsed and process CPU milliseconds across rounds. `reissue` covers preview plus approval. Its separate phase timings are included for diagnosis. Setup covers initial evaluation with index construction where applicable, or `Ledger.load` on an open database. Common input generation, database open and close, verification and reporting are outside the timers.

Candidate counts measure interpreter work, omitting the cost of finding candidates, recording history and committing updates. Timings include these costs where incurred. The baselines keep simple dictionaries without transactions, history or approval checks. They show what a conventional in-process implementation can do with explicit scope. A lower candidate count alone establishes no speedup. This synthetic, fixed-order comparison cannot establish production latency, savings on model inference, or behavior under concurrent edits and durable storage.
