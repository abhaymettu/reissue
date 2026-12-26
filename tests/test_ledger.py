from dataclasses import replace
import random
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from reissue import Case, Rule, Ledger, Stale, NeedsReview, decide

DAY = "2026-12-26"
BASE = Rule("fare", "cancellation", "credit")
STORM = Rule("storm", BASE.kind, "refund", {"origin": "ORD"}, DAY, DAY, 10)


def order(key, airport="ORD", **facts):
    return Case(key, BASE.kind, DAY, {"origin": airport, **facts} if airport else facts)


def publish(db, rules, today=None):
    p = db.preview(rules, today)
    return db.approve(rules, p.token, today, by="operations")


class Decisions(unittest.TestCase):
    def setUp(self):
        self.db = Ledger()
        self.addCleanup(self.db.close)
        self.db.load([order("chi"), order("ny", "JFK"), order("?", None), order("done")], [BASE], DAY)
        self.db.finish("done", 1)

    def test_new_rule_negative_lookup_and_stale_commit(self):
        db = self.db
        before = db.pending()
        p = db.preview([BASE, STORM])
        self.assertEqual(before, db.pending())
        self.assertEqual(2, p.candidates)
        self.assertEqual([(c.key, c.effect) for c in p.changes], [("?", "review"), ("chi", "repair")])
        self.assertEqual(db.approve([STORM, BASE], p.token, by="ops"), p)
        self.assertEqual(2, db.revision)
        with self.assertRaises(Stale):
            db.finish("chi", 1)
        with self.assertRaises(NeedsReview):
            db.finish("?", db.get("?").version)
        self.assertEqual(("origin",), db.get("?").verdict.missing)
        self.assertEqual("credit", db.finish("ny", 1).verdict.outcome)
        self.assertEqual("refund", db.get("chi").verdict.outcome)
        self.assertEqual("credit", db.get("done").verdict.outcome)
        self.assertEqual("ops", db.history("chi")[-1]["reviewer"])
        self.assertEqual(["initial", "finished"], [e["event"] for e in db.history("done")])

    def test_moved_rule_retracts_old_matches_and_adds_new(self):
        publish(self.db, [BASE, STORM])
        changed = replace(STORM, when={"origin": "JFK"})
        p = publish(self.db, [BASE, changed])
        self.assertEqual(["chi", "ny"], [c.key for c in p.changes])
        self.assertEqual(("fare",), self.db.get("chi").verdict.rules)
        self.assertEqual("refund", self.db.get("ny").verdict.outcome)
        publish(self.db, self.db.rules(1))
        self.assertTrue(all(p.verdict.outcome == "credit" for p in self.db.pending()))

    def test_policy_clock_and_scope_are_separate(self):
        rules = [BASE, replace(STORM, since="2026-12-27", until="2026-12-28")]
        self.assertEqual(0, publish(self.db, rules).candidates)
        self.assertEqual(2, publish(self.db, rules, "2026-12-27").candidates)
        self.assertEqual(0, publish(self.db, rules, "2026-12-28").candidates)
        self.assertEqual(2, publish(self.db, rules, "2026-12-29").candidates)
        with self.assertRaises(ValueError):
            self.db.preview(rules, "2026-12-27")

    def test_override_conflict_and_evidence_only(self):
        p = publish(self.db, [BASE, replace(STORM, outcome="credit")])
        self.assertEqual("evidence", p.changes[-1].effect)
        a = replace(STORM, key="exception", outcome="credit")
        publish(self.db, [BASE, a, STORM])
        self.assertEqual("conflicting rules", self.db.get("chi").verdict.reason)
        b = replace(BASE, key="all", priority=99)
        publish(self.db, [BASE, a, STORM, b])
        self.assertEqual(("all",), self.db.get("?").verdict.rules)
        self.assertFalse(publish(self.db, [BASE, STORM, b]).changes)
        publish(self.db, [])
        self.assertEqual("no applicable rule", self.db.get("ny").verdict.reason)

    def test_review_is_bound_to_work_preview_and_policy(self):
        db = self.db
        rules = [BASE, STORM]
        p = db.preview(rules)
        for policy, date in [([BASE], DAY), (rules, "2026-12-27")]:
            with self.assertRaises(Stale):
                db.approve(policy, p.token, date, by="ops")
        db.add(order("new"))
        with self.assertRaises(Stale):
            db.approve(rules, p.token, by="ops")
        self.assertEqual((BASE,), db.rules())
        with self.assertRaises(ValueError):
            db.preview([BASE, BASE])
        with self.assertRaises(ValueError):
            db.approve(rules, db.preview(rules).token, by=" ")

    def test_unrelated_work_can_finish_during_review(self):
        db = self.db
        rules = [BASE, STORM]
        plan = db.preview(rules)
        db.finish("ny", 1)
        db.add(order("miami", "MIA"))
        self.assertEqual(plan, db.approve(rules, plan.token, by="ops"))
        self.assertTrue(db.get("ny").closed)
        self.assertEqual("refund", db.get("chi").verdict.outcome)

    def test_revised_balance_invalidates_review_even_if_outcome_unchanged(self):
        db = self.db
        rules = [BASE, STORM]
        plan = db.preview(rules)
        db.revise(order("chi", cents="1134"), 1)
        self.assertNotEqual(plan.token, db.preview(rules).token)
        with self.assertRaises(Stale):
            db.approve(rules, plan.token, by="ops")
        self.assertEqual(1, db.revision)

    def test_missing_selective_field_and_wholly_unknown_scope(self):
        db = self.db
        db.add(order("basic", fare="basic"))
        db.add(order("other", fare="flex"))
        db.add(order("unknown", None, fare="basic"))
        rule = replace(STORM, when={"fare": "basic", "origin": "ORD"})
        plan = publish(db, [BASE, rule])
        self.assertEqual(["?", "basic", "chi", "unknown"], [c.key for c in plan.changes])
        self.assertEqual("refund", db.get("basic").verdict.outcome)
        self.assertEqual(("origin",), db.get("unknown").verdict.missing)
        self.assertEqual(("fare", "origin"), db.get("?").verdict.missing)
        plan = publish(db, [BASE, replace(rule, when={"unknown_field": "x", "fare": "basic"})])
        self.assertEqual(5, plan.candidates)
        self.assertEqual("review", db.get("basic").verdict.outcome)
        self.assertEqual("credit", db.get("other").verdict.outcome)

    def test_transfer_fact_repair_and_idempotent_finish(self):
        db = self.db
        p = db.transfer("chi", 1, "agent-b")
        with self.assertRaises(Stale):
            db.finish("chi", 1)
        q = db.revise(replace(p.case, facts={"origin": "LGA"}), p.version)
        publish(db, [BASE, STORM])
        self.assertEqual(q, db.get("chi"))
        self.assertTrue(db.finish("chi", q.version).closed)
        with self.assertRaises(Stale):
            db.finish("chi", q.version)
        self.assertEqual(1, sum(h["event"] == "finished" for h in db.history("chi")))

    def test_bad_inputs_and_atomic_initialization(self):
        for changes in ({"priority": True}, {"start": "2026-02-30"}, {"when": {"k": None}},
                        {"until": "2025-01-01", "since": DAY}, {"start": "20261226"}):
            with self.assertRaises(ValueError):
                replace(STORM, **changes)
        with Ledger() as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.load([order("a"), order("a")], [BASE], DAY)
            db.load([], [BASE], DAY)
            self.assertEqual((), db.pending())

    def test_compare_index_to_naive_replay_with_unknowns(self):
        rng = random.Random(1987)
        def facts():
            return {k: rng.choice("abc") for k in ("origin", "fare", "class") if rng.random() < .7}
        with Ledger() as db:
            cases = [Case(str(i), rng.choice("AB"), rng.choice([DAY, "2026-12-27"]), facts())
                     for i in range(100)]
            db.load(cases, [], DAY)
            for i in range(32):
                rules = [Rule(str(j), rng.choice("AB"), rng.choice(["yes", "no", "review"]), facts(),
                              end=rng.choice([DAY, "2026-12-27"]), priority=rng.randint(0, 3))
                         for j in range(8)]
                publish(db, rules)
                self.assertEqual([decide(p.case, rules, DAY) for p in db.pending()],
                                 [p.verdict for p in db.pending()])


class Transactions(unittest.TestCase):
    def test_cutover_and_racing_finish_have_one_winner(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "cases.sqlite"
            with Ledger(path) as db:
                db.load([order("a")], [BASE], DAY)
                review = db.preview([BASE, STORM])
            barrier = Barrier(2)
            def race(operation):
                with Ledger(path) as client:
                    barrier.wait(timeout=10)
                    try:
                        operation(client)
                    except Stale:
                        return False
                    return True
            with ThreadPoolExecutor(max_workers=2) as pool:
                a = pool.submit(race, lambda db: db.finish("a", 1))
                b = pool.submit(race, lambda db: db.approve([BASE, STORM], review.token, by="ops"))
                self.assertEqual(1, a.result() + b.result())
            with Ledger(path) as db:
                state = db.get("a")
                self.assertIn((state.closed, state.verdict.outcome), [(True, "credit"), (False, "refund")])

    def test_second_client_and_restart(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "cases.sqlite"
            with Ledger(path) as db, Ledger(path) as peer:
                db.load([order("a")], [BASE], DAY)
                plan = peer.preview([BASE, STORM])
                db.transfer("a", 1, "second")
                with self.assertRaises(Stale):
                    peer.approve([BASE, STORM], plan.token, by="ops")
                publish(db, [BASE, STORM])
            with Ledger(path) as db:
                self.assertEqual("second", db.get("a").case.owner)
                self.assertEqual("refund", db.get("a").verdict.outcome)
                self.assertEqual((BASE,), db.rules(1))
