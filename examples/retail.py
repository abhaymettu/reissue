"""Run python3 -m examples.retail to simulate a holiday exchange window."""

from reissue import Case, Ledger, Rule, Workflow

# Case dates are purchase dates. The desk accepts exchanges January 1–7.
RULES = (Rule("standard", "return", "credit"),) + tuple(
    Rule(
        f"holiday-{item}", "return", "exchange", {"item": item, "channel": "web"},
        start="2026-12-01", end="2026-12-24", priority=10,
        since="2027-01-01", until="2027-01-07",
    )
    for item in ("scarf", "hat")
)
RETURNS = (
    Case("WEB-1", "return", "2026-12-01", {"item": "scarf", "channel": "web"}),
    Case("WEB-2", "return", "2026-12-24", {"item": "hat", "channel": "web"}),
    Case("SHOP-3", "return", "2026-12-01", {"item": "scarf", "channel": "store"}),
    Case("TBD-4", "return", "2026-12-24", {"item": "hat"}),
)


def instructions(ctx):
    item = ctx.fact("item")
    if not item:
        raise ValueError("A return slip needs an item name")
    action = {
        "credit": "for store credit",
        "exchange": "to exchange it for another color",
    }[ctx.outcome()]
    return f"Bring your {item} to the returns counter {action}."


def workflow():
    return Workflow(output="slip", steps={"slip": instructions})


def advance(db, desk, day):
    rules = db.rules()  # Only the operational day changes.
    plan = db.preview(rules, today=day)
    print(f"\n{day} preview")
    for change in plan.changes:
        slip = desk.preview(db.get(change.key), change)
        if slip.value is None:
            print(f"{change.key}  Held for review. Missing {', '.join(change.after.missing)}.")
        else:
            print(f"{change.key}  {slip.value}")
    db.approve(rules, plan.token, today=day, by="returns manager")


def run():
    desk = workflow()
    with Ledger() as db:
        db.load(RETURNS, RULES, "2026-12-31")
        print(f"{db.today} WEB-1  {desk.draft(db.get('WEB-1')).value}")
        store = db.get("SHOP-3")

        advance(db, desk, "2027-01-01")
        print(f"WEB-1 approved  {desk.draft(db.get('WEB-1')).value}")
        order = db.get("WEB-2")
        print(f"WEB-2 approved  {desk.draft(order).value}")
        db.finish("WEB-2", order.version)
        desk.forget("WEB-2")

        advance(db, desk, "2027-01-08")
        print(f"WEB-1 restored  {desk.draft(db.get('WEB-1')).value}")
        completed = db.get("WEB-2")
        status = "completed" if completed.closed else "pending"
        print(f"WEB-2 {status}  {completed.verdict.outcome}")
        current = db.get("SHOP-3")
        status = "unchanged" if current == store else "changed"
        print(f"SHOP-3 {status}  {desk.draft(current).value}")


if __name__ == "__main__":
    run()
