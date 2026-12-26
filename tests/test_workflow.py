import unittest
from dataclasses import replace

from reissue import Case, Ledger, Rule, Stale, Workflow


class Drafts(unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(Ledger())
        self.case = Case("a", "ticket", "2026-12-26", {"fare": "100"})
        self.rule = Rule("base", "ticket", "credit")
        self.db.load([self.case], [self.rule], self.case.on)
        self.p = self.db.get("a")

    def edit(self, **facts):
        self.p = self.db.revise(replace(self.case, facts=facts), self.p.version)
        return self.p

    def test_absence_and_value_preserving_changes(self):
        calls = []
        def amount(ctx):
            calls.append("amount")
            return str(int(ctx.fact("fare")) - int(ctx.fact("used") or 0))
        def letter(ctx):
            calls.append("letter")
            return f'{ctx.outcome()} {ctx.step("amount")}'
        flow = Workflow("letter", {"letter": letter, "amount": amount})
        self.assertEqual("credit 100", flow.draft(self.p).value)
        self.assertEqual(["letter", "amount"], calls)
        calls.clear()
        still = flow.draft(self.edit(fare="100", other="9"))
        self.assertEqual((), still.ran)
        self.assertFalse(calls)
        same = flow.draft(self.edit(fare="110", used="10"))
        self.assertEqual(("letter",), same.reused)
        self.assertEqual(["amount"], calls)
        calls.clear()
        different = flow.draft(self.edit(fare="110", used="20"))
        self.assertEqual("credit 90", different.value)
        self.assertEqual(["amount", "letter"], calls)
        flow.forget("a")
        self.assertEqual((), flow.draft(self.p).reused)

    def test_branch_replaces_dependencies_without_reading_retired_inputs(self):
        def render(ctx):
            if ctx.fact("route") == "new":
                return ctx.step("new")
            return ctx.step("old")
        flow = Workflow("render", {"render": render, "old": lambda c: str(int(c.fact("fare"))),
                                   "new": lambda c: c.fact("new_fare")})
        self.assertEqual("100", flow.draft(self.p).value)
        next_value = flow.draft(self.edit(route="new", new_fare="75"))
        self.assertEqual({"new": "75", "render": "75"}, next_value.values)
        self.assertEqual((), flow.draft(self.edit(route="new", fare="1", new_fare="75")).ran)

    def test_rehearsal_cannot_change_active_work(self):
        flow = Workflow("letter", {"letter": lambda c: c.outcome()})
        prior = flow.draft(self.p)
        rules = [replace(self.rule, outcome="refund")]
        plan = self.db.preview(rules)
        change, = plan.changes
        self.assertEqual("refund", flow.preview(self.p, change).value)
        self.assertEqual((), flow.draft(self.p).ran)
        self.assertEqual(prior.value, flow.draft(self.p).value)
        self.db.approve(rules, plan.token, by="ops")
        changed = self.db.get("a")
        with self.assertRaises(Stale):
            flow.preview(changed, change)
        self.assertEqual("refund", flow.draft(changed).value)
        with self.assertRaises(Stale):
            flow.draft(self.db.finish("a", changed.version))

    def test_review_blocks_work_and_discards_old_draft(self):
        flow = Workflow("draft", {"draft": lambda c: c.outcome()})
        flow.draft(self.p)
        rules = [self.rule, Rule("special", "ticket", "refund", {"airport": "ORD"}, priority=1)]
        plan = self.db.preview(rules)
        self.assertIsNone(flow.preview(self.p, plan.changes[0]).value)
        self.assertEqual((), flow.draft(self.p).ran)
        self.db.approve(rules, plan.token, by="ops")
        self.p = self.db.get("a")
        self.assertIsNone(flow.draft(self.p).value)
        self.assertEqual(("draft",), flow.draft(self.edit(airport="JFK")).ran)

    def test_diamond_failures_and_atomic_cache(self):
        flow = Workflow("both", {
            "both": lambda c: c.step("one") + c.step("two"),
            "one": lambda c: c.step("fare"), "two": lambda c: c.step("fare"),
            "fare": lambda c: c.fact("fare"),
        })
        self.assertEqual(1, flow.draft(self.p).ran.count("fare"))
        with self.assertRaises(TypeError):
            flow.draft(self.edit())
        self.assertEqual((), flow.draft(self.edit(fare="100")).ran)
        for bad in ("missing", "start"):
            with self.assertRaises(ValueError):
                Workflow("start", {"start": lambda c: c.step(bad)}).draft(self.p)
