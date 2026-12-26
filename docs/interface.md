# Local API

Use `with Ledger(path) as db`. The default database lives in memory. A file path lets independent workers share the ledger. The [workflow API](workflows.md) adds draft preparation and rehearsal.

```python
from reissue import Case, Ledger, Rule

day = "2026-12-26"
fare = Rule("fare", "cancellation", "credit")
storm = Rule("storm", "cancellation", "refund", when={"origin": "ORD"},
             start=day, end=day, priority=10)
ticket = Case("ticket-1", "cancellation", day, {"origin": "ORD"})

with Ledger() as db:
    db.load([ticket], [fare], day)
    plan = db.preview([fare, storm])
    assert plan.changes[0].after.outcome == "refund"
    db.approve([fare, storm], plan.token, by="operations")
    proposal = db.get(ticket.key)
    assert db.finish(ticket.key, proposal.version).closed
```

Every write is a separate transaction.

* db.load(cases, rules, today) initializes an empty ledger. Pass iterables of Case and Rule plus an ISO day.
* db.preview(rules, today=None) proposes a full replacement snapshot. A new day can expire a policy. Returns a Preview with .token (str), .candidates (int) and .changes (tuple of Change). Each change has .key, .version (the reviewed case version), .owner, .before and .after (Verdict) and .effect (one of "repair", "review", "evidence"). Candidates whose effective evidence and answer are unchanged are omitted from changes.
* db.approve(rules, token, today=None, *, by) binds approval to the ledger identity, current policy revision, proposed rules and day, and the versions and effects of all changed proposals. Approval recomputes the plan under the write lock. Other cases can progress during review. Adding a new affected case, transferring one or editing its facts requires a fresh preview. Returns a Preview. Use the same proposed day as the preview. The reviewer name is attribution within a trusted process. Only approval publishes a snapshot.
* db.add(case) opens a new case under the active rules. db.history(key) returns its decision events and reviewers. To revert the rules, preview and approve an earlier db.rules(revision) on the current operational day. This creates a new revision.
* db.get(key) returns a Proposal with .case, .verdict, .version (int), .closed (bool). db.pending() returns pending proposals in key order. db.rules(revision=None) returns a tuple of Rule. db.revision and db.today are properties.
* db.transfer(key, version, owner) and db.revise(case, version) replace the owner or case facts respectively, returning a new Proposal. db.finish(key, version) checks the proposal and records a simulated action. A replaced or closed proposal raises Stale. Review raises NeedsReview. The ledger has no external effects.
* Rule bounds start and end apply to case.on inclusive. Bounds since and until apply to the operational day inclusive. Conditions conjoin exact string comparisons. All potentially decisive missing values go to review. Higher integer priority wins. Tied winners with incompatible outcomes need review.
