# Preview the reply a traveler would receive

From the repository root, run the [support desk rehearsal](rehearse.py).

```sh
python3 -m examples.rehearse
```

The desk has three pending cancellations. The [existing fare rule](before.md)
offers credit. Before approving the [storm waiver](storm.md), operations can
see the proposed reply for ORD-7 and which worker would handle it.

| Stage | Destination | Draft |
| --- | --- | --- |
| Before | credit-desk | We can offer you $218.40 in travel credit for your next flight. |
| Waiver preview | refund-desk | We can refund $218.40 to your original payment method. |
| After approval | refund-desk | We can refund $218.40 to your original payment method. |
| After fare correction | refund-desk | We can refund $193.40 to your original payment method. |

The balance step subtracts 12,280 used cents from 34,120 paid cents. The
waiver changes only the decision, so the desk reuses the 21,840 cents and
reruns the destination and message steps. Previewing leaves the original
draft in place. After approval the worker drafts against the approved policy.

Then reservations corrects the used amount to 14,780 cents. The desk
recalculates the balance and rewrites the reply. It keeps the refund
destination because the outcome stayed the same.

TBD-2 lacks an origin. During preview and after approval, the worker runs
no steps for this case. JFK-5 is outside the waiver, so its original draft
stays in place.

The rehearsal runs in memory. Each step reads its inputs through the
workflow context so changes are visible to the worker. The printed
destination is a routing suggestion. No case changes hands, no reply is
sent and no payment occurs. The [two-client example](README.md) demonstrates
a versioned handoff.
