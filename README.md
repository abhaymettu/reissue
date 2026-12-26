# Reissue

An airline adds a storm waiver after the support desk has drafted thousands of replies. Which customers now qualify for refunds? Which replies can still go out? Which calculations can the desk keep?

Reissue compiles an edit to a policy into a set of changes to unfinished work. An operator can inspect the new replies before approval. An agent waking up with an obsolete draft cannot complete it in the ledger.

## Try a change

Run from this checkout with Python 3.11 or later. No account or package install is needed.

```sh
python3 -m examples.rehearse
```

The old policy gives everyone a credit. [One additional rule](examples/storm.md) changes that for travelers departing Chicago on December 26.

```reissue
storm: For cancellation on 2026-12-26 when origin=ORD, issue refund at priority 10.
```

The support desk sees both messages before publishing the rule.

```text
ORD-7 before  credit-desk
  We can offer you $218.40 in travel credit for your next flight.
  Ran balance, destination, message.
ORD-7 preview  refund-desk
  We can refund $218.40 to your original payment method.
  Ran destination, message.
  Reused balance.
TBD-2 preview  Held for review. Missing origin.
```

Now change the amount already used on that ticket. The calculation and message run again. The desk assignment stays valid. The example also leaves a New York ticket alone.

For a second domain, run `python3 -m examples.retail`. A holiday exception expires with no document edits. The desk restores the original terms on an open return and preserves a completed exchange.

## The dependency is a question

When the first worker asked which rules applied, the waiver didn't exist. Saving the pages it read would miss the change. Reissue records each pending question as a case kind, date and facts. An insertion probes that index for cases the new rule could affect. An edit or removal also checks the old scope. Cases missing a decisive fact go to review.

1. **Preview.** Compare the complete proposed rule set with the active one. Show the prior decision, new decision, supporting rules and responsible worker. Rehearse changes to draft text through the [workflow API](docs/workflows.md).
2. **Approve.** Recompute the effects in a write transaction. If a new case would change, or a reviewed case has moved, require a fresh preview. Unrelated work can finish during review.
3. **Finish.** A worker must present the current proposal version. The ledger verifies the decision before recording completion. Completed work remains historical.

## Run it across processes

```sh
python3 -m reissue demo
python3 -m examples.handoff  # also needs Node.js
```

In the [handoff](examples/README.md), Python drafts a credit. The policy changes. The old job is rejected and a Node.js worker records the corrected refund. All actions are simulated.

To try your own rules, use a fresh directory for the database or supply a new path with `--db`. The following commands run from the repository root.

```sh
python3 -m reissue init examples/before.md examples/cases.json --today 2026-12-26
python3 -m reissue finish ORD-4 1
python3 -m reissue preview examples/storm.md
# Use the token printed by preview. This JSON projection encodes the same rules.
python3 -m reissue approve examples/storm.json --by operations --token TOKEN
python3 -m reissue history ORD-7
```

Use `--json` before a command for machine-readable output. To install the CLI in a virtual environment, run `python3 -m pip install .`.

## Scope

This is an offline prototype. It supports a [controlled Markdown grammar and a structured workspace snapshot](docs/sources.md). The integration supplies case facts, advances the operational day and uses the ledger at completion. The reviewer name is local attribution. The guarantees end at the SQLite transaction. There is no live workspace connection, automatic interpretation of arbitrary prose or protection for a payment sent outside the ledger.

[Local API](docs/interface.md) · [Measured results](docs/results.md) · [Replay methodology](docs/benchmark.md) · [Controlled comparison](docs/matched.md)

```sh
python3 -m unittest discover -v
python3 -m benchmarks.replay --cases 10000 --rounds 3
python3 -m benchmarks.matched --cases 10000 --rounds 4
```
