"""Reproduce with python3 -m unittest tests.test_mutations."""

import random
import unittest
from dataclasses import replace

from benchmarks.replay import BASE, TODAY, check_plan, reference, tiers
from reissue import Case, Ledger, NeedsReview, Rule, Stale


FIELDS = {
    "cancellation": {"origin": ("MSN", "ORD"), "fare": ("basic", "flex")},
    "exchange": {"sku": ("S01", "S02"), "channel": ("shop", "web")},
}
DAYS = ("2027-01-10", "2027-01-11", "2027-01-12", "2027-01-13")


class Mutations(unittest.TestCase):
    def check_pending(self, db, cases, policy):
        rows = db.pending()
        self.assertEqual(len(rows), len(cases))
        self.assertEqual({p.case.key: p.case for p in rows}, cases)
        for p in rows:
            self.assertFalse(p.closed)
            self.assertEqual(p.verdict, reference(cases[p.case.key], policy), p.case.key)
        return {p.case.key: p for p in rows}

    def test_replay_with_live_case_edits(self):
        rng = random.Random(46991)

        def facts(kind):
            return {k: rng.choice(values) for k, values in FIELDS[kind].items()}

        cases = {}
        for i in range(40):
            kind = BASE[i % 2].kind
            data = {k: v for k, v in facts(kind).items() if rng.random() < 0.7}
            case = Case(f"initial-{i}", kind, rng.choice(DAYS), data, rng.choice(("a", "b")))
            cases[case.key] = case

        with Ledger() as db:
            db.load(cases.values(), BASE, TODAY)
            policy, closed = tiers(BASE), {}
            self.check_pending(db, cases, policy)
            for step in range(24):
                base, other = BASE[step % 2], BASE[1 - step % 2]
                when = facts(base.kind)
                mode = (step // 2) % 4

                # Change an existing record's indexed values and sometimes remove a field.
                key = rng.choice([k for k, c in cases.items() if c.kind == base.kind])
                old = db.get(key)
                data = when.copy()
                if mode == 1:
                    del data[rng.choice(list(data))]
                dates = [day for day in DAYS[:3] if day != cases[key].on]
                cases[key] = replace(cases[key], facts=data, on=rng.choice(dates))
                edited = db.revise(cases[key], old.version)
                self.check_pending(db, cases, policy)
                owner = "b" if cases[key].owner == "a" else "a"
                cases[key] = replace(cases[key], owner=owner)
                db.transfer(key, edited.version, owner)
                self.check_pending(db, cases, policy)
                for version in (old.version, edited.version):
                    with self.assertRaises(Stale):
                        db.finish(key, version)

                # Arrivals under the previous policy can start in review. The later date
                # gives another agent an independent decision to finish across cutover.
                arrival = Case(f"new-{step}", other.kind, rng.choice(DAYS[:3]), {}, "b")
                unrelated = Case(f"later-{step}", other.kind, DAYS[-1], facts(other.kind), "a")
                for case in (arrival, unrelated):
                    db.add(case)
                    cases[case.key] = case
                    before = self.check_pending(db, cases, policy)

                # Reuse one rule ID across domains, including evidence-only edits and ties.
                outcome = base.outcome if mode == 0 else "exception"
                rule = Rule("override", base.kind, outcome, when, DAYS[0], DAYS[2], priority=3)
                rules = [*BASE, rule]
                if mode == 2:
                    rules.append(replace(rule, key="local", outcome=base.outcome))
                policy = tiers(rules)
                expected = {}
                for k, case in cases.items():
                    prior, after = before[k].verdict, reference(case, policy)
                    if prior == after:
                        continue
                    effect = "review" if after.outcome == "review" else "repair"
                    if after.outcome == prior.outcome:
                        effect = "evidence"
                    expected[k] = (case.owner, prior, after, effect)
                self.assertEqual(expected[key][3], ("evidence", "review", "review", "repair")[mode])
                preview = db.preview(rules)
                check_plan(f"preview {step}", expected, preview)
                self.assertEqual(before, {p.case.key: p for p in db.pending()})
                approved = db.approve(rules, preview.token, by="operations")
                check_plan(f"approval {step}", expected, approved)
                current = self.check_pending(db, cases, policy)

                for k, proposal in before.items():
                    if k in expected:
                        with self.assertRaises(Stale):
                            db.finish(k, proposal.version)
                    else:
                        self.assertEqual(current[k], proposal)
                if mode in (1, 2):
                    with self.assertRaises(NeedsReview):
                        db.finish(key, current[key].version)

                ready = [before[unrelated.key]]
                if mode == 3:
                    ready.append(current[key])
                for p in ready:
                    k = p.case.key
                    done = db.finish(k, p.version)
                    self.assertTrue(done.closed)
                    self.assertEqual((done.case, done.verdict), (cases[k], p.verdict))
                    del cases[k]
                    closed[k] = done
                    self.check_pending(db, cases, policy)
                for k, historical in closed.items():
                    self.assertEqual(db.get(k), historical)
