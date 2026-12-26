"""Measure the effect of candidate selection inside otherwise identical ledgers."""

import argparse
import json
from contextlib import ExitStack
from itertools import zip_longest
from statistics import median

from reissue.ledger import Ledger, _proposal
from .replay import BASE, TODAY, Workflow, check_plan, compare, revisions, timed, workload


class ScanLedger(Ledger):
    def _candidates(self, scopes):
        # Every case in the workload is pending. Stream the table in storage order.
        for row in self._db.execute("SELECT * FROM work NOT INDEXED WHERE closed=0"):
            yield _proposal(row)


METHODS = (("selected", Ledger), ("scan", ScanLedger))


def cutover(db, rules, day):
    proposed = db.preview(rules, day)
    return proposed, db.approve(rules, proposed.token, day, by="simulation")


def check_state(label, ledgers, full):
    rows = ledgers["selected"].pending()
    if rows != ledgers["scan"].pending() or len(rows) != len(full.cases):
        raise AssertionError(f"{label}: pending proposals or versions differ")
    compare(label, full.verdicts, {row.case.key: row.verdict for row in rows})
    for row in rows:
        if row.closed or row.case != full.cases[row.case.key]:
            raise AssertionError(f"{label}: unexpected pending proposal {row}")
    return {row.case.key: row.version for row in rows}


def trial(cases, methods, setup, steps):
    full = Workflow(cases, indexed=False)
    with ExitStack() as stack:
        ledgers = {}
        for name, cls in methods:
            db = ledgers[name] = stack.enter_context(cls())
            with timed(setup, name):
                db.load(cases.values(), BASE, TODAY)
        versions = check_state("setup", ledgers, full)

        for edit, rules, day in revisions():
            row = steps.setdefault(edit, {})
            plans = {}
            for name, db in ledgers.items():
                with timed(row, name):
                    plans[name] = cutover(db, rules, day)

            # Run the independent interpreter and all checks outside both timers.
            total, expected = full.update(rules, day)
            work = {}
            for name, (preview, approval) in plans.items():
                label = f"{edit} {name}"
                check_plan(label, expected, preview)
                if preview != approval or any(c.version != versions[c.key] for c in preview.changes):
                    raise AssertionError(f"{label}: approval or reviewed versions differ")
                if not len(expected) <= preview.candidates <= total:
                    raise AssertionError(f"{label}: impossible candidate count")
                db = ledgers[name]
                if db.today != day or {r.key: r for r in db.rules()} != {r.key: r for r in rules}:
                    raise AssertionError(f"{label}: incorrect policy")
                work[name] = preview.candidates + approval.candidates
            if work["scan"] != 2 * total or row.setdefault("evaluations", work) != work:
                raise AssertionError(f"{edit}: incomplete scan or inconsistent evaluation counts")
            row["changes"] = len(expected)
            current = check_state(edit, ledgers, full)
            if {k for k in versions if versions[k] != current[k]} != expected.keys():
                raise AssertionError(f"{edit}: incorrect proposal invalidation")
            versions = current

        histories = (db._db.execute("SELECT * FROM history ORDER BY item, version")
                     for db in ledgers.values())
        if any(a != b for a, b in zip_longest(*histories)):
            raise AssertionError("decision histories differ")


def summarize(rows):
    """Each clock contains one measurement per round. Sum before taking medians."""
    summary = {"evaluations": {}, "wall_ms": {}, "cpu_ms": {}}
    for name, _ in METHODS:
        summary["evaluations"][name] = sum(row["evaluations"][name] for row in rows)
        for clock in ("wall_ms", "cpu_ms"):
            samples = zip(*(row[clock][name] for row in rows), strict=True)
            summary[clock][name] = round(median(sum(s) for s in samples), 4)
    return summary


def run(count=10_000, rounds=3):
    cases = {case.key: case for case in workload(count)}
    setup = {"evaluations": {name: count for name, _ in METHODS}}
    steps, first = {}, []
    for i in range(rounds):
        methods = METHODS[::-1] if i % 2 else METHODS
        first.append(methods[0][0])
        trial(cases, methods, setup, steps)
    rows = list(steps.values())
    totals = {
        "sparse": summarize([row for edit, row in steps.items() if edit != "broad"]),
        "all": summarize(rows),
        "setup_and_all": summarize([setup, *rows]),
    }
    return dict(cases=count, rounds=rounds, first=first, timing="median", parity=True,
                setup=summarize([setup]),
                steps={k: {"changes": v["changes"], **summarize([v])} for k, v in steps.items()},
                totals=totals)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=int, default=10_000)
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()
    if min(args.cases, args.rounds) < 1:
        parser.error("--cases and --rounds must be positive")
    print(json.dumps(run(args.cases, args.rounds), indent=2))


if __name__ == "__main__":
    main()
