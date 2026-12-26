"""Boundary, partial-knowledge, stale-approval, restart, CLI, and fuzz tests for Range & Adapter."""

from __future__ import annotations

import io
import json
import random
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, replace
from itertools import groupby
from operator import attrgetter
from pathlib import Path
from threading import Barrier

from reissue import (
    Adapter,
    Case,
    Ledger,
    NeedsReview,
    Range,
    Rule,
    Stale,
    StepContext,
    TeamSpec,
    Verdict,
    decide,
    facts_from,
)
from reissue.cli import main as cli_main
from reissue.model import INT64_MAX, INT64_MIN
from reissue.sources import load_rules

DAY = "2027-02-01"


def _independent_decide(case: Case, rules: list[Rule] | tuple[Rule, ...], today: str) -> Verdict:
    """Completely independent priority-tier evaluator (never calls reissue.decide)."""
    active = [r for r in rules if r.kind == case.kind and r.since <= today <= r.until and r.start <= case.on <= r.end]
    active.sort(key=attrgetter("priority"), reverse=True)
    evidence: list[str] = []
    unknown: set[str] = set()
    outcomes: set[str] = set()
    for _, tier in groupby(active, key=attrgetter("priority")):
        for rule in tier:
            falsified = False
            missing: list[str] = []
            for k, cond in rule.when.items():
                if k not in case.facts:
                    missing.append(k)
                    continue
                val = case.facts[k]
                if isinstance(cond, Range):
                    if type(val) is not int:
                        missing.append(k)
                    else:
                        if (cond.low is not None and val < cond.low) or (cond.high is not None and val > cond.high):
                            falsified = True
                            break
                else:
                    if type(val) is not str:
                        missing.append(k)
                    elif val != cond:
                        falsified = True
                        break
            if falsified:
                continue
            evidence.append(rule.key)
            if missing:
                unknown.update(missing)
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
    (outcome,) = outcomes
    return Verdict(outcome, "manual rule" if outcome == "review" else "matched", keys)


def _publish(db: Ledger, rules, today=None):
    plan = db.preview(rules, today)
    return db.approve(rules, plan.token, today, by="ops")


class ThresholdCoreTests(unittest.TestCase):
    def test_true_boundary_cases_and_validation(self):
        # Range validation: empty, inverted, bool, float, out-of-int64 rejected
        for bad in (
            lambda: Range(),
            lambda: Range(10, 9),
            lambda: Range(True, 10),
            lambda: Range(0, 10.5),
            lambda: Range(low=INT64_MIN - 1),
            lambda: Range(high=INT64_MAX + 1),
            lambda: Range.below(INT64_MIN),
            lambda: Range.above(INT64_MAX),
        ):
            with self.assertRaises(ValueError):
                bad()

        # Case.facts rejects bool and int64 overflow
        with self.assertRaises(ValueError):
            Case("c", "po", DAY, {"urgent": True})  # type: ignore[dict-item]
        with self.assertRaises(ValueError):
            Case("c", "po", DAY, {"amt": INT64_MAX + 1})

        # True boundary points around 500_000 and 750_000 + exact point + negative + int64 extremes
        rules_5k = (
            Rule("small", "po", "auto", {"amount_cents": Range.below(500_000)}),
            Rule("mid", "po", "mgr", {"amount_cents": Range(500_000, 2_499_999)}),
            Rule("large", "po", "vp", {"amount_cents": Range(low=2_500_000)}),
            Rule("exact-zero", "po", "zero-audit", {"amount_cents": Range(0, 0)}, priority=5),
            Rule("negative", "po", "credit-memo", {"amount_cents": Range.below(0)}, priority=5),
            Rule("min64", "po", "extreme-low", {"amount_cents": Range(INT64_MIN, INT64_MIN)}, priority=10),
            Rule("max64", "po", "extreme-high", {"amount_cents": Range(INT64_MAX, INT64_MAX)}, priority=10),
        )
        cases = [
            Case("min64", "po", DAY, {"amount_cents": INT64_MIN}),
            Case("neg", "po", DAY, {"amount_cents": -1}),
            Case("zero", "po", DAY, {"amount_cents": 0}),
            Case("below5k", "po", DAY, {"amount_cents": 499_999}),
            Case("at5k", "po", DAY, {"amount_cents": 500_000}),
            Case("above5k", "po", DAY, {"amount_cents": 500_001}),
            Case("below750", "po", DAY, {"amount_cents": 749_999}),
            Case("at750", "po", DAY, {"amount_cents": 750_000}),
            Case("below25k", "po", DAY, {"amount_cents": 2_499_999}),
            Case("at25k", "po", DAY, {"amount_cents": 2_500_000}),
            Case("max64", "po", DAY, {"amount_cents": INT64_MAX}),
        ]
        with Ledger() as db:
            db.load(cases, rules_5k, DAY)
            expected_initial = {
                "min64": "extreme-low",
                "neg": "credit-memo",
                "zero": "zero-audit",
                "below5k": "auto",
                "at5k": "mgr",
                "above5k": "mgr",
                "below750": "mgr",
                "at750": "mgr",
                "below25k": "mgr",
                "at25k": "vp",
                "max64": "extreme-high",
            }
            for k, exp in expected_initial.items():
                self.assertEqual(db.get(k).verdict.outcome, exp, k)

            # Move threshold 500_000 -> 750_000 with ZERO case migration!
            rules_750 = (
                Rule("small", "po", "auto", {"amount_cents": Range.below(750_000)}),
                Rule("mid", "po", "mgr", {"amount_cents": Range(750_000, 2_499_999)}),
                *rules_5k[2:],
            )
            plan = _publish(db, rules_750)
            # Symmetric-diff interval [500_000, 749_999] scans ONLY the 3 cases in that band!
            self.assertEqual(plan.candidates, 3)
            self.assertEqual([c.key for c in plan.changes], ["above5k", "at5k", "below750"])
            self.assertEqual(db.get("below750").verdict.outcome, "auto")
            self.assertEqual(db.get("at750").verdict.outcome, "mgr")

            # Also verify INT64_MIN / INT64_MAX single-sided <-> bounded threshold shifts never overflow
            edge_rules_1 = (Rule("r", "po", "ok", {"amount_cents": Range(high=100)}),)
            edge_rules_2 = (Rule("r", "po", "ok", {"amount_cents": Range(INT64_MIN, 100)}),)
            edge_rules_3 = (Rule("r", "po", "ok", {"amount_cents": Range(INT64_MIN + 1, 100)}),)
            edge_rules_4 = (Rule("r", "po", "ok", {"amount_cents": Range(low=100)}),)
            edge_rules_5 = (Rule("r", "po", "ok", {"amount_cents": Range(100, INT64_MAX)}),)
            edge_rules_6 = (Rule("r", "po", "ok", {"amount_cents": Range(100, INT64_MAX - 1)}),)
            for pol in (edge_rules_1, edge_rules_2, edge_rules_3, edge_rules_4, edge_rules_5, edge_rules_6):
                _publish(db, pol)
                for p in db.pending():
                    self.assertEqual(p.verdict, _independent_decide(p.case, pol, DAY))

    def test_inserts_partial_knowledge_and_type_ambiguity(self):
        base = Rule("base", "po", "auto")
        high_spend = Rule("cfo", "po", "cfo_review", {"amount_cents": Range(low=500_000)}, priority=10)
        override = Rule("blocked-vendor", "po", "reject", {"vendor": "BAD"}, priority=20)
        cases = [
            Case("known-low", "po", DAY, {"amount_cents": 200_000, "vendor": "GOOD"}),
            Case("known-high", "po", DAY, {"amount_cents": 500_000, "vendor": "GOOD"}),
            Case("missing-amt", "po", DAY, {"vendor": "GOOD"}),
            Case("str-amt", "po", DAY, {"amount_cents": "TBD", "vendor": "GOOD"}),
            Case("str-digits", "po", DAY, {"amount_cents": "900000", "vendor": "GOOD"}),
            Case("shadowed", "po", DAY, {"vendor": "BAD"}),  # higher-priority definite rule shadows missing amount!
            Case("int-vendor", "po", DAY, {"amount_cents": 200_000, "vendor": 42}),  # wrong type on string rule!
        ]
        with Ledger() as db:
            db.load(cases, [base], DAY)
            # Insert numeric rule + higher-priority string rule
            plan = _publish(db, [base, high_spend, override])
            self.assertEqual(db.get("known-low").verdict.outcome, "auto")
            self.assertEqual(db.get("known-high").verdict.outcome, "cfo_review")
            # Missing amount AND non-integer strings MUST route to review (never silently auto-approved!)
            for k in ("missing-amt", "str-amt", "str-digits"):
                v = db.get(k).verdict
                self.assertEqual(v.outcome, "review", k)
                self.assertEqual(v.missing, ("amount_cents",), k)
                with self.assertRaises(NeedsReview):
                    db.finish(k, db.get(k).version)
            # Higher-priority definite vendor rule settles shadowed case cleanly (NOT review!)
            self.assertEqual(db.get("shadowed").verdict.outcome, "reject")
            # Integer on string-tested field routes to review (ambiguous type!)
            self.assertEqual(db.get("int-vendor").verdict.outcome, "review")
            self.assertEqual(db.get("int-vendor").verdict.missing, ("vendor",))

            # Revise str-amt with a real integer -> exits review cleanly!
            p = db.get("str-amt")
            fixed = db.revise(replace(p.case, facts={"amount_cents": 100_000, "vendor": "GOOD"}), p.version)
            self.assertEqual(fixed.verdict.outcome, "auto")
            self.assertTrue(db.finish("str-amt", fixed.version).closed)

            # New case inserted after cutover with missing amount starts in review
            added = db.add(Case("late-insert", "po", DAY, {"vendor": "GOOD"}))
            self.assertEqual(added.verdict.outcome, "review")
            self.assertEqual(added.verdict.missing, ("amount_cents",))

    def test_stale_approvals_concurrent_race_and_restart(self):
        rules_v1 = (
            Rule("small", "po", "auto", {"amount_cents": Range.below(500_000)}),
            Rule("mid", "po", "mgr", {"amount_cents": Range(low=500_000)}),
        )
        rules_v2 = (
            Rule("small", "po", "auto", {"amount_cents": Range.below(750_000)}),
            Rule("mid", "po", "mgr", {"amount_cents": Range(low=750_000)}),
        )
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "ledger.sqlite"
            with Ledger(path) as db:
                db.load(
                    [
                        Case("A-cross", "po", DAY, {"amount_cents": 620_000}),
                        Case("B-unrel", "po", DAY, {"amount_cents": 100_000}),
                        Case("C-race", "po", DAY, {"amount_cents": 650_000}),
                    ],
                    rules_v1,
                    DAY,
                )
                plan = db.preview(rules_v2)
                # Unrelated case finishing during preview does NOT invalidate approval
                db.finish("B-unrel", 1)
                # Affected case edit DOES invalidate preview token
                db.revise(Case("A-cross", "po", DAY, {"amount_cents": 625_000}), 1)
                with self.assertRaises(Stale):
                    db.approve(rules_v2, plan.token, by="ops")
                # Fresh preview succeeds and races cleanly against finish on C-race
                fresh = db.preview(rules_v2)

            barrier = Barrier(2)

            def race(fn):
                with Ledger(path) as client:
                    barrier.wait(timeout=10)
                    try:
                        fn(client)
                        return True
                    except Stale:
                        return False

            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(race, lambda c: c.finish("C-race", 1))
                f2 = pool.submit(race, lambda c: c.approve(rules_v2, fresh.token, by="ops"))
                self.assertEqual(1, f1.result() + f2.result())

            # Reopen after restart: verify persisted rules (with Range!), int facts, and stale block
            with Ledger(path) as reopened:
                if reopened.revision == 2:
                    self.assertEqual(reopened.rules(), tuple(sorted(rules_v2, key=attrgetter("key"))))
                    self.assertEqual(reopened.get("A-cross").verdict.outcome, "auto")
                    with self.assertRaises(Stale):
                        reopened.finish("A-cross", 1)
                else:
                    self.assertTrue(reopened.get("C-race").closed)
                    self.assertEqual(reopened.rules(), tuple(sorted(rules_v1, key=attrgetter("key"))))
                    plan3 = reopened.preview(rules_v2)
                    reopened.approve(rules_v2, plan3.token, by="ops")
                self.assertEqual(reopened.get("A-cross").case.facts["amount_cents"], 625_000)

    def test_sources_markdown_json_and_cli_cutover(self):
        md = """
# Purchase Policy

```reissue
small: For hardware_po when amount_cents < 750000, issue auto_approve.
mid: For hardware_po when amount_cents >= 750000 and amount_cents < 2500000, issue manager_signoff.
large: For hardware_po when amount_cents >= 2500000, issue vp_signoff.
freeze: For hardware_po on 2027-02-01 through 2027-02-14 when category=compute and amount_cents > 100000, issue cfo_review at priority 10.
```
"""
        json_doc = {
            "object": "list",
            "has_more": False,
            "next_cursor": None,
            "results": [
                {
                    "object": "page",
                    "properties": {
                        "Key": {"type": "title", "title": [{"type": "text", "plain_text": "small"}]},
                        "Kind": {"type": "select", "select": {"name": "hardware_po"}},
                        "Outcome": {"type": "select", "select": {"name": "auto_approve"}},
                        "Conditions": {"type": "multi_select", "multi_select": [{"name": "amount_cents<750000"}]},
                        "Priority": {"type": "number", "number": 0},
                        "Case dates": {"type": "date", "date": None},
                        "Active dates": {"type": "date", "date": None},
                    },
                },
                {
                    "object": "page",
                    "properties": {
                        "Key": {"type": "title", "title": [{"type": "text", "plain_text": "mid"}]},
                        "Kind": {"type": "select", "select": {"name": "hardware_po"}},
                        "Outcome": {"type": "select", "select": {"name": "manager_signoff"}},
                        "Conditions": {
                            "type": "multi_select",
                            "multi_select": [{"name": "amount_cents>=750000"}, {"name": "amount_cents<2500000"}],
                        },
                        "Priority": {"type": "number", "number": 0},
                        "Case dates": {"type": "date", "date": None},
                        "Active dates": {"type": "date", "date": None},
                    },
                },
                {
                    "object": "page",
                    "properties": {
                        "Key": {"type": "title", "title": [{"type": "text", "plain_text": "large"}]},
                        "Kind": {"type": "select", "select": {"name": "hardware_po"}},
                        "Outcome": {"type": "select", "select": {"name": "vp_signoff"}},
                        "Conditions": {"type": "multi_select", "multi_select": [{"name": "amount_cents>=2500000"}]},
                        "Priority": {"type": "number", "number": 0},
                        "Case dates": {"type": "date", "date": None},
                        "Active dates": {"type": "date", "date": None},
                    },
                },
                {
                    "object": "page",
                    "properties": {
                        "Key": {"type": "title", "title": [{"type": "text", "plain_text": "freeze"}]},
                        "Kind": {"type": "select", "select": {"name": "hardware_po"}},
                        "Outcome": {"type": "select", "select": {"name": "cfo_review"}},
                        "Conditions": {
                            "type": "multi_select",
                            "multi_select": [{"name": "category=compute"}, {"name": "amount_cents > 100000"}],
                        },
                        "Priority": {"type": "number", "number": 10},
                        "Case dates": {"type": "date", "date": {"start": "2027-02-01", "end": "2027-02-14"}},
                        "Active dates": {"type": "date", "date": None},
                    },
                },
            ],
        }

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_md = root / "policy_v2.md"
            p_json = root / "policy_v2.json"
            p_v1 = root / "policy_v1.md"
            p_cases = root / "cases.json"
            db_file = root / "po.sqlite"
            p_v1.write_text(
                "```reissue\nsmall: For hardware_po when amount_cents < 500000, issue auto_approve.\n"
                "mid: For hardware_po when amount_cents >= 500000, issue manager_signoff.\n```\n",
                encoding="utf-8",
            )
            p_md.write_text(md, encoding="utf-8")
            p_json.write_text(json.dumps(json_doc), encoding="utf-8")
            p_cases.write_text(
                json.dumps([
                    {"key": "PO-1", "kind": "hardware_po", "on": DAY, "facts": {"amount_cents": 620000, "category": "laptop"}},
                    {"key": "PO-2", "kind": "hardware_po", "on": DAY, "facts": {"amount_cents": 150000, "category": "compute"}},
                    {"key": "PO-3", "kind": "hardware_po", "on": DAY, "facts": {"category": "compute"}},
                ]),
                encoding="utf-8",
            )
            self.assertEqual(load_rules(p_md), load_rules(p_json))

            # Reject invalid numeric syntax (float, empty range, duplicate lower, mixing = and >=)
            for bad_line in (
                "a: For po when amount >= 10.5, issue ok.",
                "a: For po when amount >= 500 and amount < 500, issue ok.",
                "a: For po when amount > 500 and amount < 501, issue ok.",
                "a: For po when amount >= 100 and amount >= 200, issue ok.",
                "a: For po when amount=100 and amount >= 50, issue ok.",
                "a: For po when amount != 100, issue ok.",
                "a: For po when amount > 9223372036854775807, issue ok.",
            ):
                bad_file = root / "bad.md"
                bad_file.write_text(f"```reissue\n{bad_line}\n```\n", encoding="utf-8")
                with self.subTest(bad_line=bad_line), self.assertRaises(ValueError):
                    load_rules(bad_file)

            # End-to-end CLI cutover across processes using .md preview and .json approve
            def run_cli(*args, expect=0):
                with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                    code = cli_main(["--db", str(db_file), "--json", *map(str, args)])
                self.assertEqual(code, expect, err.getvalue())
                return json.loads(out.getvalue()) if expect == 0 else err.getvalue()

            self.assertEqual(run_cli("init", p_v1, p_cases, "--today", DAY)["loaded"], 3)
            self.assertEqual(run_cli("show", "PO-1")["verdict"]["outcome"], "manager_signoff")
            plan = run_cli("preview", p_md)
            self.assertEqual(plan, run_cli("approve", p_json, "--by", "finance", "--token", plan["token"]))
            self.assertEqual(run_cli("show", "PO-1")["verdict"]["outcome"], "auto_approve")
            self.assertEqual(run_cli("show", "PO-2")["verdict"]["outcome"], "cfo_review")
            self.assertEqual(run_cli("show", "PO-3")["verdict"]["outcome"], "review")
            run_cli("finish", "PO-1", 1, expect=3)  # stale pre-cutover version rejected!
            run_cli("finish", "PO-3", run_cli("show", "PO-3")["version"], expect=4)  # review rejected!

    def test_differential_fuzz_ranges_and_threshold_moves(self):
        rng = random.Random(20261226)
        days = (DAY, "2027-02-02")

        def rand_facts():
            f: dict[str, str | int] = {}
            if rng.random() < 0.75:
                f["cat"] = rng.choice(("a", "b", "c"))
            elif rng.random() < 0.15:
                f["cat"] = rng.choice((1, 2))  # wrong-type int on string field!
            if rng.random() < 0.75:
                f["amt"] = rng.choice((-100, 0, 99, 100, 101, 250, 499, 500, 501, 1000))
            elif rng.random() < 0.15:
                f["amt"] = "TBD"  # wrong-type string on numeric field!
            if rng.random() < 0.6:
                f["qty"] = rng.choice((1, 5, 10, 20))
            return f

        def rand_range():
            mode = rng.choice(("low", "high", "both", "point"))
            pts = (-100, 0, 100, 250, 500, 1000)
            if mode == "low":
                return Range(low=rng.choice(pts))
            if mode == "high":
                return Range(high=rng.choice(pts))
            if mode == "point":
                p = rng.choice(pts)
                return Range(p, p)
            a, b = sorted((rng.choice(pts), rng.choice(pts)))
            return Range(a, b)

        cases = [Case(f"c-{i}", rng.choice(("X", "Y")), rng.choice(days), rand_facts()) for i in range(100)]
        with Ledger() as db:
            db.load(cases, [], DAY)
            prev_rules: list[Rule] = []
            for step in range(50):
                # Mix fresh rule sets and threshold-only shifts on existing rule keys!
                if step % 2 == 1 and prev_rules:
                    rules = []
                    for r in prev_rules:
                        if "amt" in r.when and isinstance(r.when["amt"], Range) and rng.random() < 0.7:
                            rules.append(replace(r, when={**r.when, "amt": rand_range()}))
                        else:
                            rules.append(r)
                else:
                    rules = []
                    for j in range(7):
                        when: dict[str, str | Range] = {}
                        if rng.random() < 0.6:
                            when["cat"] = rng.choice(("a", "b", "c"))
                        if rng.random() < 0.7:
                            when["amt"] = rand_range()
                        if rng.random() < 0.3:
                            when["qty"] = Range(low=rng.choice((1, 10)))
                        rules.append(
                            Rule(
                                f"r-{j}",
                                rng.choice(("X", "Y")),
                                rng.choice(("approve", "hold", "review")),
                                when,
                                end=rng.choice(days),
                                priority=rng.randint(0, 3),
                            )
                        )
                _publish(db, rules)
                prev_rules = rules
                for p in db.pending():
                    exp = _independent_decide(p.case, rules, DAY)
                    self.assertEqual(p.verdict, exp, f"step={step} case={p.case}")
                    self.assertEqual(decide(p.case, rules, DAY), exp)

    def test_broad_threshold_change_and_missing_under_shift(self):
        # Broad change affecting almost everyone + missing/wrong-type stability under shift
        rules_v1 = (
            Rule("small", "po", "auto", {"amount_cents": Range.below(500_000)}),
            Rule("mid", "po", "mgr", {"amount_cents": Range(low=500_000)}),
        )
        rules_broad = (
            Rule("small", "po", "auto", {"amount_cents": Range.below(10_000_000)}),
            Rule("mid", "po", "mgr", {"amount_cents": Range(low=10_000_000)}),
        )
        cases = [Case(f"p-{i:03d}", "po", DAY, {"amount_cents": 500_000 + i * 10_000}) for i in range(95)]
        cases.extend([
            Case("stay-small", "po", DAY, {"amount_cents": 100_000}),
            Case("stay-mid", "po", DAY, {"amount_cents": 12_000_000}),
            Case("missing-amt", "po", DAY, {}),
            Case("wrong-type", "po", DAY, {"amount_cents": "TBD"}),
            Case("closed-mid", "po", DAY, {"amount_cents": 600_000}),
        ])
        with Ledger() as db:
            db.load(cases, rules_v1, DAY)
            db.finish("closed-mid", 1)
            plan = _publish(db, rules_broad)
            # 95 cases crossed [500_000, 9_999_999]; stay-small, stay-mid, closed-mid untouched!
            self.assertEqual(len(plan.changes), 95)
            self.assertEqual(db.get("stay-small").verdict.outcome, "auto")
            self.assertEqual(db.get("stay-mid").verdict.outcome, "mgr")
            self.assertEqual(db.get("missing-amt").verdict.outcome, "review")
            self.assertEqual(db.get("wrong-type").verdict.outcome, "review")
            self.assertTrue(db.get("closed-mid").closed)
            self.assertEqual(db.get("closed-mid").verdict.outcome, "mgr")
            for p in db.pending():
                self.assertEqual(p.verdict, _independent_decide(p.case, rules_broad, DAY))


@dataclass(frozen=True)
class _Nested:
    country: str | None
    score: float  # unsupported scalar -> safely omitted by facts_from


@dataclass(frozen=True)
class _Item:
    key: str
    on: str
    owner: str
    amount_cents: int
    urgent: bool
    nested: _Nested
    tags: tuple[str, ...]


class AdapterSafetyAndRestartTests(unittest.TestCase):
    def test_facts_from_preserves_int_omits_float_and_view_is_read_only(self):
        rec = _Item("I-1", DAY, "alice", 620_000, True, _Nested("US", 0.95), ("a", "b"))
        facts = facts_from(rec, exclude=frozenset({"key", "on", "owner"}))
        self.assertEqual(facts, {"amount_cents": 620_000, "urgent": "true", "nested.country": "US"})
        self.assertIs(type(facts["amount_cents"]), int)
        self.assertNotIn("nested.score", facts)
        self.assertNotIn("tags", facts)

        def bad_mutator(ctx: StepContext):
            ctx.record.urgent = False  # must fail: read-only!
            return "nope"

        spec = TeamSpec(
            kind="item",
            record_type=_Item,
            key_of=lambda r: r.key,
            date_of=lambda r: r.on,
            owner_of=lambda r: r.owner,
            set_owner=lambda r, o: replace(r, owner=o),
            output="out",
            steps={"out": bad_mutator},
            exclude_fields=frozenset({"key", "on", "owner"}),
        )
        with Adapter() as app:
            app.register(spec)
            app.load([rec], [Rule("r", "item", "ok")], DAY)
            with self.assertRaises(AttributeError):
                app.draft("I-1")

    def test_adapter_persisted_restart_and_attach(self):
        calls: list[str] = []

        def make_spec():
            return TeamSpec(
                kind="item",
                record_type=_Item,
                key_of=lambda r: r.key,
                date_of=lambda r: r.on,
                owner_of=lambda r: r.owner,
                set_owner=lambda r, o: replace(r, owner=o),
                output="summary",
                steps={
                    "base": lambda ctx: (calls.append("base"), ctx.record.amount_cents + 1)[1],
                    "summary": lambda ctx: (
                        calls.append("summary"),
                        f"{ctx.key}:{ctx.owner}:{ctx.outcome}:{ctx.step('base')}",
                    )[1],
                },
                exclude_fields=frozenset({"key", "on", "owner"}),
            )

        rec = _Item("I-1", DAY, "alice", 620_000, False, _Nested("US", 0.5), ("x",))
        r1 = (Rule("small", "item", "auto", {"amount_cents": Range.below(500_000)}),
              Rule("mid", "item", "mgr", {"amount_cents": Range(low=500_000)}))
        r2 = (Rule("small", "item", "auto", {"amount_cents": Range.below(750_000)}),
              Rule("mid", "item", "mgr", {"amount_cents": Range(low=750_000)}))

        with tempfile.TemporaryDirectory() as td:
            db_path = str(Path(td) / "adapter.sqlite")
            with Adapter(db_path) as app:
                app.register(make_spec())
                app.load([rec], r1, DAY)
                self.assertEqual(app.draft("I-1").value, "I-1:alice:mgr:620001")
                plan, rehearsed = app.preview(r2)
                self.assertEqual(rehearsed["I-1"].value, "I-1:alice:auto:620001")
                self.assertEqual(rehearsed["I-1"].reused, ("base",))
                app.approve(r2, plan.token, by="ops")

            # Restart into fresh Adapter instance: step cache is cold, ledger state survives!
            calls.clear()
            with Adapter(db_path) as reopened:
                reopened.register(make_spec())
                with self.assertRaises(KeyError):
                    reopened.draft("I-1")  # fails clearly if records not attached yet
                reopened.attach([rec])
                res = reopened.draft("I-1")
                self.assertEqual(res.value, "I-1:alice:auto:620001")
                self.assertEqual(calls, ["summary", "base"])  # cold cache warmed cleanly
                with self.assertRaises(Stale):
                    reopened.finish("I-1", 1)  # pre-cutover version still rejected after restart!
                self.assertTrue(reopened.finish("I-1", reopened.get("I-1").version).closed)


if __name__ == "__main__":
    unittest.main()
