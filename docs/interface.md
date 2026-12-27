# Local API

Reissue exposes two layers over the same SQLite ledger:

1. **`Adapter`** — bind preexisting typed Python dataclasses and step functions across one or more teams (`app.bind(...)`), project facts automatically (`facts_from`), track step reads without manual dependency keys, and rehearse policy cutovers before approval.
2. **`Ledger`** — the lower-level versioned SQLite engine (`Case`, `Rule`, `Range`, `preview`, `approve`, `finish`, `history`) for custom integrations or cross-language workers via the `reissue` CLI.

## Multi-team Adapter (`Adapter.bind`)

Use `with Adapter(path) as app`. The default database lives in memory; a file path persists ledger proposals, versions, and history across restarts.

```python
from dataclasses import dataclass
from reissue import Adapter, Range, Rule

@dataclass(frozen=True)
class Purchase:
    req_id: str
    day: str
    approver: str
    amount_cents: int
    vendor_country: str

day = "2027-03-01"
rules = [
    Rule("base", "purchase", "manager"),
    Rule("cfo", "purchase", "cfo", {"amount_cents": Range(low=500_000)}, priority=10),
]

with Adapter() as app:
    app.bind(
        "purchase",
        Purchase,
        key="req_id",
        on="day",
        owner="approver",
        steps={
            "summary": lambda ctx: f"{ctx.record.vendor_country} ${ctx.record.amount_cents / 100:.2f}",
            "packet": lambda ctx: f"[{ctx.outcome}] {ctx.step('summary')} ({ctx.owner})",
        },
    )
    app.load([Purchase("PO-1", day, "alice", 420_000, "US")], rules, day)
    before = app.draft("PO-1")  # "[manager] US $4200.00 (alice)"

    # Lower the CFO threshold from $5,000 to $3,800 without migrating cases
    tighter = [rules[0], Rule("cfo", "purchase", "cfo", {"amount_cents": Range(low=380_000)}, priority=10)]
    plan, rehearsed = app.preview(tighter)
    assert plan.changes[0].after.outcome == "cfo"
    assert rehearsed["PO-1"].reused == ("summary",)
    app.approve(tighter, plan.token, by="finance-ops")
```

- `app.bind(kind, record_type, *, key, on, owner, steps, output=None, set_owner=None, derived=None, exclude=(), replace_existing=False)` registers a dataclass workflow and returns `self` so multiple teams can chain onto one ledger. String field names passed for `key`, `on`, and `owner` are validated against `record_type` and automatically excluded from `facts_from()` so identifiers do not leak into rule postings; `output` defaults to the final step in `steps`. Duplicate `kind` or `record_type` bindings raise `ValueError` unless `replace_existing=True`.
- `app.register(TeamSpec(...))` provides explicit callable hooks when records are not plain dataclasses. `transfer()` requires an attached verified record and a `set_owner` handler, checks that key, type, and owner stay consistent, validates and recomputes derived facts before committing to SQLite, and leaves SQLite untouched if `set_owner` raises. Use `app.db.transfer(...)` directly for low-level ledger-only owner updates without attached domain records.
- `facts_from(obj, *, derived=None, exclude=frozenset())` projects nested dataclasses and `Mapping` values into `Case.facts`: exact signed 64-bit `int` values are preserved for `Range` predicates, `bool` becomes `"true"`/`"false"`, valid trimmed `str` and `str` subclasses (including `StrEnum` and `(str, Enum)`) are kept for both values and mapping keys using their underlying text, conflicting dotted paths raise `ValueError`, and `None`, floats, collections, and invalid text controls (`""`, padded whitespace, `"\0"`) are omitted so rules referencing them route safely to `review`.
- `app.replace_steps(kind, updates)` swaps step functions on code upgrades; unchanged upstream steps remain reusable while replaced steps rerun.
- `app.attach(records)` re-attaches domain records from application storage after reopening a persisted SQLite database or after another worker revises a case, pinning each record to SQLite's current input revision. `draft()`, `preview()`, and `transfer()` verify attached records against both SQLite's input revision and persisted facts and raise `Stale` if another worker revised the record (including unprojected fields like tuples). **Trust boundary:** calling `attach(records)` asserts that the supplied records are current as of the ledger's latest input revision for any unprojected fields omitted from policy facts. Step caches live in process memory; proposals, versions, policy revisions, and history persist in SQLite.
- **Record contract:** pass frozen dataclasses or copy-on-write records through `app.revise(record, version)` rather than mutating attached records in place. Steps must return concrete values (returning a tracked `ctx.record` view raises `TypeError`), read changing inputs through `ctx.record`, `ctx.step(name)`, and `ctx.{key,on,owner,outcome,rules,reason}`, and stay deterministic.

## Low-level Ledger API

Use `with Ledger(path) as db`. The default database lives in memory. A file path lets independent workers share the ledger. The [workflow API](workflows.md) adds standalone string-fact draft rehearsal.

```python
from reissue import Case, Ledger, Range, Rule

day = "2026-12-26"
fare = Rule("fare", "cancellation", "credit")
storm = Rule("storm", "cancellation", "refund", when={"origin": "ORD"},
             start=day, end=day, priority=10)
ticket = Case("ticket-1", "cancellation", day, {"origin": "ORD", "fare_cents": 25_000})

with Ledger() as db:
    db.load([ticket], [fare], day)
    plan = db.preview([fare, storm])
    assert plan.changes[0].after.outcome == "refund"
    db.approve([fare, storm], plan.token, by="operations")
    proposal = db.get(ticket.key)
    assert db.finish(ticket.key, proposal.version).closed
```

Every write is a separate SQLite transaction.

* `db.load(cases, rules, today)` initializes an empty ledger. Pass iterables of `Case` and `Rule` plus an ISO day (`YYYY-MM-DD`).
* `db.preview(rules, today=None)` proposes a full replacement snapshot. A new day can expire a policy. Returns a `Preview` with `.token` (`str`), `.candidates` (`int`), and `.changes` (`tuple[Change, ...]`). Each `Change` has `.key`, `.version`, `.owner`, `.before` and `.after` (`Verdict`), and `.effect` (`"repair"`, `"review"`, or `"evidence"`).
* `db.approve(rules, token, today=None, *, by)` binds approval to the ledger identity, current policy revision, proposed rules and day, and the versions and effects of all changed proposals. Approval recomputes the plan under the write lock. Unrelated cases can finish during review; any change to an affected case requires a fresh preview.
* `db.add(case)` opens a new case under active rules. `db.history(key)` returns decision events and reviewers. To revert rules, preview and approve an earlier `db.rules(revision)` on the current day.
* `db.get(key)` returns a `Proposal` (`.case`, `.verdict`, `.version`, `.closed`). `db.pending()` returns open proposals in key order. `db.rules(revision=None)` returns `tuple[Rule, ...]`. `db.revision` and `db.today` are properties.
* `db.transfer(key, version, owner)` and `db.revise(case, version)` replace owner or facts, returning a new `Proposal`. `db.finish(key, version)` checks the version and active verdict before recording completion. A superseded or closed proposal raises `Stale`; an unresolved `"review"` raises `NeedsReview`.
* `Range(low=None, high=None)` (plus `Range.above(n)` and `Range.below(n)`) matches inclusive signed 64-bit integer intervals. When a single numeric range shifts while overlapping its previous bounds, the ledger probes only the symmetric-difference band plus cases with missing or non-integer values for that field.
* Rule bounds `start`/`end` apply to `case.on` inclusive; `since`/`until` apply to the operational day inclusive. Conditions conjoin exact string comparisons (including valid `str` subclasses) and `Range` predicates. Potentially decisive missing or wrong-type facts route to `review`. Higher signed 32-bit integer priority wins; conflicting tied outcomes route to `review`.
