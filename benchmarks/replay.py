"""Cross-check each policy revision against full replay and an indexed workflow."""

import argparse
import json
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import replace
from itertools import groupby
from operator import attrgetter
from statistics import median
from time import perf_counter_ns, process_time_ns

from reissue import Case, Ledger, Rule, Verdict


TODAY = "2027-01-01"
BASE = (Rule("fare", "cancellation", "charge-fee"), Rule("returns", "exchange", "decline"))


def workload(count):
    """Pairs of agents handle distinct cases drawn from the same deterministic mix."""
    for i in range(count):
        batch, lane = divmod(i // 2, 4)
        owner = f"agent-{i % 2 + 1}"
        on = f"2027-01-{10 + (batch + lane) % 7:02}"
        if lane:
            kind = "cancellation"
            facts = {"fare": "flex" if batch % 5 == 4 else "basic"}
            origin = (3 * batch + lane - 1) % 41
            if origin != 40:
                facts["origin"] = f"A{origin:02}"
        else:
            kind = "exchange"
            facts = {"sku": f"S{batch % 13:02}", "channel": "web" if batch % 3 else "shop"}
        yield Case(f"case-{i:06}", kind, on, facts, owner)


def revisions():
    storm = Rule("storm", "cancellation", "waive-fee", {"origin": "A00", "fare": "basic"},
                 start="2027-01-10", end="2027-01-12", priority=10, until="2027-01-02")
    moved = replace(storm, when={"origin": "A01", "fare": "basic"}, end="2027-01-14")
    exception = Rule("promotion", "exchange", "accept", {"sku": "S00", "channel": "web"},
                     priority=1)
    supplier = replace(exception, key="supplier")
    waived = (*BASE, moved)
    retail = (*waived, exception)
    yield "insert_waiver", (*BASE, storm), TODAY
    yield "move_waiver", waived, TODAY
    yield "retail_exception", retail, TODAY
    yield "corroborate", (*retail, supplier), TODAY
    yield "conflict", (*retail, replace(supplier, outcome="decline")), TODAY
    yield "remove_exceptions", waived, TODAY
    yield "expire_waiver", waived, "2027-01-03"
    yield "broad", (replace(BASE[0], outcome="credit"), replace(BASE[1], outcome="accept")), "2027-01-03"


def tiers(active):
    priority = attrgetter("priority")
    ordered = sorted(active, key=priority, reverse=True)
    return [list(group) for _, group in groupby(ordered, priority)]


def reference(case, policy):
    """Work down priority tiers until a definite match bounds all possible winners."""
    evidence, unknown, outcomes = [], set(), set()
    for tier in policy:
        for rule in tier:
            if rule.kind != case.kind or not rule.start <= case.on <= rule.end:
                continue
            if not all(case.facts.get(k, v) == v for k, v in rule.when.items()):
                continue
            evidence.append(rule.key)
            absent = [k for k in rule.when if k not in case.facts]
            if absent:
                unknown.update(absent)
            else:
                outcomes.add(rule.outcome)
        if outcomes:
            break
    keys = tuple(sorted(evidence))
    if unknown:
        return Verdict("review", "missing facts", keys, tuple(sorted(unknown)))
    if not outcomes:
        return Verdict("review", "no applicable rule")
    if len(outcomes) > 1:
        return Verdict("review", "conflicting rules", keys)
    outcome, = outcomes
    return Verdict(outcome, "manual rule" if outcome == "review" else "matched", keys)


class Buckets:
    """Maintain case keys by kind and by each observed fact, including absent values."""

    def __init__(self, cases):
        self.cases = cases
        self.kinds = defaultdict(set)
        self.values = {}
        for case in cases.values():
            self.kinds[case.kind].add(case.key)
        fields = {(c.kind, field) for c in cases.values() for field in c.facts}
        for kind, field in fields:
            buckets = defaultdict(set)
            for key in self.kinds[kind]:
                buckets[cases[key].facts.get(field)].add(key)
            self.values[kind, field] = buckets

    def scope(self, rule):
        pools = [self.kinds[rule.kind]]
        for field, value in rule.when.items():
            buckets = self.values.get((rule.kind, field))
            if buckets is not None:  # A wholly new field is unknown for every case.
                pools.append(buckets[value] | buckets[None])
        return {key for key in set.intersection(*pools)
                if rule.start <= self.cases[key].on <= rule.end}

    def affected(self, old, new):
        result = set()
        for key in old.keys() | new.keys():
            if old.get(key) != new.get(key):
                for snapshot in old, new:
                    if key in snapshot:
                        result.update(self.scope(snapshot[key]))
        return result


class Workflow:
    """An in-memory workflow that can publish its changes after one evaluation pass."""

    def __init__(self, cases, *, indexed):
        self.cases = cases
        self.index = Buckets(cases) if indexed else None
        self.active = {r.key: r for r in BASE if r.since <= TODAY <= r.until}
        policy = tiers(self.active.values())
        self.verdicts = {key: reference(case, policy) for key, case in cases.items()}

    def update(self, rules, today):
        active = {r.key: r for r in rules if r.since <= today <= r.until}
        keys = self.index.affected(self.active, active) if self.index else self.cases.keys()
        policy = tiers(active.values())
        changes = {}
        for key in keys:
            case = self.cases[key]
            before = self.verdicts[key]
            after = reference(case, policy)
            if before != after:
                if before.outcome == after.outcome:
                    effect = "evidence"
                else:
                    effect = "review" if after.outcome == "review" else "repair"
                changes[key] = (case.owner, before, after, effect)
        for key, (_, _, after, _) in changes.items():
            self.verdicts[key] = after
        self.active = active
        return len(keys), changes


def compare(label, expected, actual):
    if expected != actual:
        for key in sorted(expected.keys() | actual.keys()):
            if expected.get(key) != actual.get(key):
                raise AssertionError(f"{label}, {key}: expected {expected.get(key)}, got {actual.get(key)}")


def check_pending(label, full, db):
    rows = list(db.pending())
    if len(rows) != len(full.cases):
        raise AssertionError(f"{label}: expected {len(full.cases)} pending cases, got {len(rows)}")
    compare(label, full.verdicts, {row.case.key: row.verdict for row in rows})
    for row in rows:
        if row.closed or row.case != full.cases[row.case.key]:
            raise AssertionError(f"{label}: unexpected pending proposal {row}")


def check_plan(label, expected, plan):
    actual = {c.key: (c.owner, c.before, c.after, c.effect) for c in plan.changes}
    if len(actual) != len(plan.changes):
        raise AssertionError(f"{label}: duplicate changes")
    compare(label, expected, actual)


@contextmanager
def timed(row, method):
    wall, cpu = perf_counter_ns(), process_time_ns()
    yield
    elapsed, used = perf_counter_ns() - wall, process_time_ns() - cpu
    row.setdefault("wall_ms", {}).setdefault(method, []).append(elapsed / 1e6)
    row.setdefault("cpu_ms", {}).setdefault(method, []).append(used / 1e6)


def run(count, rounds=1):
    cases = {case.key: case for case in workload(count)}
    setup, steps = {}, {}
    for _ in range(rounds):
        with timed(setup, "full"):
            full = Workflow(cases, indexed=False)
        with timed(setup, "indexed"):
            indexed = Workflow(cases, indexed=True)
        with Ledger() as db:
            with timed(setup, "reissue_load"):
                db.load(cases.values(), BASE, TODAY)
            check_pending("load", full, db)
            for name, rules, day in revisions():
                row = steps.setdefault(name, {})
                with timed(row, "full"):
                    total, expected = full.update(rules, day)
                with timed(row, "indexed"):
                    selected, incremental = indexed.update(rules, day)
                with timed(row, "reissue"):
                    with timed(row, "preview"):
                        preview = db.preview(rules, day)
                    with timed(row, "approve"):
                        approved = db.approve(rules, preview.token, day, by="simulation")
                compare(f"{name} indexed", expected, incremental)
                compare(f"{name} indexed state", full.verdicts, indexed.verdicts)
                check_plan(f"{name} preview", expected, preview)
                check_plan(f"{name} approve", expected, approved)
                check_pending(name, full, db)
                if db.today != day or {r.key: r for r in db.rules()} != {r.key: r for r in rules}:
                    raise AssertionError(f"{name}: wrong approved snapshot")
                candidates = dict(full=total, indexed=selected, preview=preview.candidates,
                                  approve=approved.candidates)
                if not all(len(expected) <= n <= count for n in candidates.values()):
                    raise AssertionError(f"{name}: impossible candidate counts {candidates}")
                effects = Counter(change[3] for change in expected.values())
                row.update(parity=True, repair=effects["repair"], review=effects["review"],
                           evidence=effects["evidence"], outcome_changes=effects["repair"] + effects["review"],
                           owners=dict(Counter(change[0] for change in expected.values())),
                           candidates=candidates,
                           unchanged_candidates={k: n - len(expected) for k, n in candidates.items()})
    for row in [setup, *steps.values()]:
        for clock in ("wall_ms", "cpu_ms"):
            row[clock] = {k: round(median(v), 4) for k, v in row[clock].items()}
    return dict(cases=count, rounds=rounds, model_calls=0, timing="median", setup=setup, steps=steps)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=int, default=10_000)
    parser.add_argument("--rounds", type=int, default=1)
    args = parser.parse_args()
    if min(args.cases, args.rounds) < 1:
        parser.error("--cases and --rounds must be positive")
    print(json.dumps(run(args.cases, args.rounds), indent=2))


if __name__ == "__main__":
    main()
