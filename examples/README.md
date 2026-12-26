# A storm waiver arrives between drafting and finishing

Run the example from the repository root with Python 3.11+ and Node.js on
your path. It uses a temporary SQLite file and makes no network calls or
payments.

```sh
python3 -m examples.handoff
```

```text
Python drafted a $218.40 credit for T41 v1.
Preview T41  credit -> refund
Preview T42  credit -> review
Operations approved policy revision 2.
Blocked stale T41 v1.
T42 stays open for review. Missing origin.
Transferred T41 v3 to refund-desk.
Node.js recorded a simulated refund of $218.40 for T41.
```

[Reservations](handoff.py) calculated the unused ticket value once. It saved
the result as a case fact in cents and drafted a credit under [the old
fare rule](before.md). The [storm waiver](storm.md) adds a higher-priority
refund for cancellations from ORD on December 26. The script previews and
approves that change as a simulated operations reviewer. T42 has no origin
on file, so even its latest proposal cannot finish automatically.

[The Node.js desk](desk.mjs) receives T41's key and assigned version. It uses
the CLI to read the corrected proposal and saved balance, checks the
assignment, and asks the ledger to finish that exact version. A change
between reading and finishing stops the job. The desk prints a simulated
receipt only after the ledger records completion.

The example assumes the waiver changes the payment method and leaves the
unused value intact. The reservations client owns that calculation. Reissue
doesn't track its inputs or recompute arbitrary business logic.
