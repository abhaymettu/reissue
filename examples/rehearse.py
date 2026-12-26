"""Rehearse a support reply under a proposed storm waiver. Nothing is sent."""

from dataclasses import replace
from pathlib import Path

from reissue import Case, Ledger, Workflow
from reissue.sources import load_rules

HERE = Path(__file__).resolve().parent
DAY = "2026-12-26"


def balance(ctx):
    paid, used = ctx.fact("paid_cents"), ctx.fact("used_cents")
    if any(n is None or not n.isascii() or not n.isdecimal() for n in (paid, used)):
        raise ValueError("expected paid and used amounts in whole, nonnegative cents")
    unused = int(paid) - int(used)
    if unused <= 0:
        raise ValueError("no positive balance for a credit or refund")
    return str(unused)


def destination(ctx):
    return {"credit": "credit-desk", "refund": "refund-desk"}[ctx.outcome()]


def message(ctx):
    cents = int(ctx.step("balance"))
    amount = f"${cents // 100}.{cents % 100:02d}"
    return {
        "credit-desk": f"We can offer you {amount} in travel credit for your next flight.",
        "refund-desk": f"We can refund {amount} to your original payment method.",
    }[ctx.step("destination")]


def workflow():
    return Workflow(output="message", steps={
        "balance": balance, "destination": destination, "message": message,
    })


def show(label, draft, verdict):
    if draft.value is None:
        print(f"{label}  Held for review. Missing {', '.join(verdict.missing)}.")
        return
    print(f"{label}  {draft.values['destination']}")
    print(f"  {draft.value}")
    if draft.ran:
        print(f"  Ran {', '.join(sorted(draft.ran))}.")
    if draft.reused:
        print(f"  Reused {', '.join(sorted(draft.reused))}.")


def run():
    flow = workflow()
    amounts = {"paid_cents": "34120", "used_cents": "12280"}
    cases = [
        Case("ORD-7", "cancellation", DAY, {**amounts, "origin": "ORD"}),
        Case("TBD-2", "cancellation", DAY, amounts),
        Case("JFK-5", "cancellation", DAY, {**amounts, "origin": "JFK"}),
    ]
    with Ledger() as db:
        db.load(cases, load_rules(HERE / "before.md"), DAY)
        original = {p.case.key: p for p in db.pending()}
        before = {key: flow.draft(p) for key, p in original.items()}
        show("ORD-7 before", before["ORD-7"], original["ORD-7"].verdict)

        waiver = load_rules(HERE / "storm.md")
        plan = db.preview(waiver)
        for change in plan.changes:
            preview = flow.preview(db.get(change.key), change)
            show(f"{change.key} preview", preview, change.after)

        db.approve(waiver, plan.token, by="operations")
        for proposal in db.pending():
            key = proposal.case.key
            if proposal == original[key]:
                print(f"{key} unchanged  {before[key].value}")
            else:
                show(f"{key} after approval", flow.draft(proposal), proposal.verdict)

        # The traveler used another $25 of the ticket. Only the fare inputs change.
        approved = db.get("ORD-7")
        facts = {**approved.case.facts, "used_cents": "14780"}
        revised = db.revise(replace(approved.case, facts=facts), approved.version)
        show("ORD-7 after fare correction", flow.draft(revised), revised.verdict)


if __name__ == "__main__":
    run()
