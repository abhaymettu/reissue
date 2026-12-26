# Reusing a calculation

Each worker defines pure Python steps. A step reads a case fact, the selected outcome, or another step's result. Reissue records those reads as the step runs. The worker supplies the business logic. It does not write invalidation rules.

```python
from reissue import Workflow

def balance(ctx):
    return str(int(ctx.fact("paid_cents")) - int(ctx.fact("used_cents")))

def reply(ctx):
    return f'{ctx.outcome()} for {ctx.step("balance")} cents'

desk = Workflow(output="reply", steps={"reply": reply, "balance": balance})
```

Given a cancellation with both amounts, render the current proposal and then rehearse a policy change.

```python
original = db.get("ORD-7")
current = desk.draft(original)
plan = db.preview(waiver)
change = next(c for c in plan.changes if c.key == original.case.key)
suggested = desk.preview(original, change)
print(current.value, suggested.value, suggested.reused)
```

See [the complete example](../examples/rehearse.py) for a worker that validates the amounts and reroutes a reply. A rehearsal does not alter the ledger or replace the current draft. After approval, fetch the proposal again, call `desk.draft(proposal)` and pass that proposal's exact version to `db.finish`. A `Stale` response requires reading the latest proposal and reconsidering the work. Never attach a newer version to an old draft.

## What gets reused

- `ctx.fact(key)` returns a string or `None`. A missing value is a dependency. Filling it can invalidate the result.
- `ctx.outcome()` returns the policy decision. A change of supporting evidence can keep this value stable.
- `ctx.step(name)` evaluates a named step at most once per render. Each step must return a string. Steps can branch. On the first changed input the worker runs that step again and replaces its former reads. If a child returns the same value, its callers can still be reused.
- `Render` contains the output in `.value`, a dictionary of reached step results in `.values`, and the step names in `.ran` and `.reused`. A case requiring review gets no output and runs no steps.

## Contract

Use one workflow instance per trusted worker, ledger and recipe version. Only read changing inputs through the supplied context. Keep steps deterministic, with no external calls, side effects, mutable globals or dependence on the current time. Let child errors propagate. Reissue cannot discover hidden inputs. When code changes, construct a new workflow.

The cache lives in process memory. Call `desk.forget(key)` to release it when a case finishes or the worker loses access. Only ledger proposals and history survive restart. A second worker can use facts saved in the ledger or recalculate from its own recipe. The approval binds the policy and proposal changes. It does not sign the generated text or verify worker code.
