# Reissue

**Change one operational rule and preview, approve, and repair every open decision it affects—without migrating cases or hand-maintaining invalidation keys.**

Reissue is a zero-dependency Python 3.11+ library and CLI backed by SQLite. Reach for it when agents or services have drafts in flight and a policy exception, threshold shift, or expiry arrives before those actions finish.

[Quickstart](#quickstart) · [Python API](docs/interface.md) · [Results](docs/results.md) · [License](#license)

<p>
  <picture>
    <source media="(max-width: 767px)" srcset="docs/hero-small.svg">
    <img src="docs/hero.svg" alt="Adding a storm waiver for ORD leaves completed ORD-4 and unchanged JFK-5 untouched, holds TBD-2 for review because its origin is missing, blocks stale ORD-7 v1 credit-desk, and repairs ORD-7 v2 to refund-desk while reusing the ticket balance.">
  </picture>
</p>

One new storm waiver arrives while four cancellations sit in the ledger. Completed `ORD-4` stays historical, `JFK-5` is skipped, `TBD-2` pauses for human review on a missing origin, and `ORD-7` blocks its stale credit draft while repairing to a refund that reuses the ticket balance calculation.

## How it works

**Index the open question, not the pages read.** Saving documents an agent consulted misses a newly added exception. Reissue indexes open case facts (exact strings, `StrEnum` subtypes, and signed 64-bit integer `Range` bounds) alongside missing-fact shapes, running `27.4×` faster than full replay on seven narrow edits in a [10,000-case synthetic ledger](docs/results.md).

**Track step dependencies automatically.** Register preexisting frozen dataclasses across teams with `Adapter.bind(...)` and let steps read `ctx.record` directly. Across three heterogeneous workflows (1,200 open records), `Adapter.bind` took **29 LOC** of client code with **0 manual dependency branches** versus **155 LOC** and **11 counted conditional branches** for a matched explicit-dependency rival, with **0 observed stale drafts** in the benchmark ([details](docs/results.md)).

**Preview once, approve atomically, block stale completions.** `preview()` rehearses draft updates without mutating live work. `approve()` recomputes the diff under a SQLite write lock against the preview token. `finish()` rejects any worker carrying a superseded version with `Stale` and routes ambiguous or conflicting cases to `review`.

## Quickstart

Requires Python 3.11+ and SQLite (bundled with Python). No third-party packages, accounts, or network access are needed.

```sh
git clone https://github.com/abhaymettu/reissue.git
cd reissue
python3 -m examples.rehearse
```

```text
ORD-7 before  credit-desk
  We can offer you $218.40 in travel credit for your next flight.
  Ran balance, destination, message.
ORD-7 preview  refund-desk
  We can refund $218.40 to your original payment method.
  Ran destination, message.
  Reused balance.
TBD-2 preview  Held for review. Missing origin.
JFK-5 unchanged  We can offer you $218.40 in travel credit for your next flight.
```

To install the library and `reissue` CLI into a virtual environment, run `python3 -m pip install .` and `reissue demo`.

### Connect your own dataclasses

Bind one or more teams onto a single SQLite ledger with `Adapter.bind(...)`. Here a purchase approval threshold drops from `$5,000` to `$3,800` while a draft is open:

```python
from dataclasses import dataclass
from reissue import Adapter, Range, Rule

@dataclass(frozen=True)
class Purchase:
    req_id: str
    day: str
    approver: str
    amount_cents: int
    country: str

day = "2027-03-01"
rules = [
    Rule("base", "purchase", "manager"),
    Rule("cfo", "purchase", "cfo", {"amount_cents": Range(low=500_000)}, priority=10),
]

with Adapter() as app:
    app.bind(
        "purchase", Purchase, key="req_id", on="day", owner="approver",
        steps={
            "summary": lambda ctx: f"{ctx.record.country} ${ctx.record.amount_cents / 100:.2f}",
            "packet": lambda ctx: f"[{ctx.outcome}] {ctx.step('summary')} ({ctx.owner})",
        },
    )
    app.load([Purchase("PO-1", day, "alice", 420_000, "US")], rules, day)
    print("before:", app.draft("PO-1").value)

    tighter = [
        rules[0],
        Rule("cfo", "purchase", "cfo", {"amount_cents": Range(low=380_000)}, priority=10),
    ]
    plan, rehearsed = app.preview(tighter)
    print("preview:", rehearsed["PO-1"].value, "reused:", rehearsed["PO-1"].reused)
    app.approve(tighter, plan.token, by="finance-ops")
```

```text
before: [manager] US $4200.00 (alice)
preview: [cfo] US $4200.00 (alice) reused: ('summary',)
```

Reissue enforces its stale-action boundary at the SQLite transaction. It does not intercept external payments or side effects executed outside `finish()`, and it does not parse arbitrary English prose—rules use the [Python API](docs/interface.md) or the [structured Markdown/JSON policy format](docs/sources.md).

<details>
<summary>Record contract, storage, and performance trade-offs</summary>

- **Record contract:** pass frozen dataclasses or copy-on-write records via `app.revise(record, version)` rather than mutating attached records in place. Step functions must return concrete values (not tracked `ctx.record` views) and read changing inputs through `ctx.record`, `ctx.step(...)`, and `ctx.{key,on,owner,outcome,rules,reason}`.
- **Persistence:** proposals, policy revisions, versions, and audit history persist in SQLite; step caches live in process memory. After a restart or another worker's `revise()`, call `app.attach(records)` with the latest records (stale attachments—including cross-worker edits to unprojected tuples—raise `Stale`; calling `attach()` asserts the supplied records are current for unprojected fields).
- **When simpler wins:** on cheap domestic formatting, whole-draft recomputation is faster (`1.03×` ongoing wall / `1.15×` CPU); on policy changes affecting nearly every open case, index selection adds overhead over a full scan; on cold startup (`1.46×` paired on `98ed0a1`) and cold restart (`1.35×–2.38×` ratio of medians across workloads on `98ed0a1`, rising to `4.92×` paired on 3-team restart after adding cross-worker stale-attachment verification), initial reflection and read-trace recording cost more than hand-written extractors. Full revision-pinned numbers live in [docs/results.md](docs/results.md).

</details>

## Verification

Run from the repository root with Python 3.11+ (Node.js is only needed for `examples.handoff`):

| Check | Expect |
| --- | --- |
| `python3 -m unittest discover` | `Ran 59 tests ... OK` |
| `python3 -m reissue demo` | `Approved · old ORD-7 proposal blocked` |
| `python3 -m examples.retail` | Expires holiday exception, keeps closed exchange |
| `python3 -m examples.handoff` | Python blocks stale v1; Node.js finishes v3 |

Full multi-team and draft-reuse benchmark commands live in [docs/results.md](docs/results.md#reproduce).

## License

[MIT](LICENSE)
