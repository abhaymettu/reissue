import unittest
from dataclasses import replace

from benchmarks.replay import Buckets, reference, run, tiers
from reissue import Case, Rule, Verdict


class ReplayTests(unittest.TestCase):
    def test_decisive_unknowns_stop_at_first_definite_tier(self):
        case = Case("one", "exchange", "2027-01-01", {"sku": "S01"})
        rules = [
            Rule("higher", "exchange", "accept", {"channel": "web"}, priority=2),
            Rule("known", "exchange", "decline", priority=1),
            Rule("peer", "exchange", "decline", {"region": "east"}, priority=1),
            Rule("lower", "exchange", "accept", {"supplier": "local"}),
            Rule("excluded", "exchange", "accept", {"sku": "S02", "size": "S"}, priority=3),
        ]
        self.assertEqual(reference(case, tiers(rules)), Verdict(
            "review", "missing facts", ("higher", "known", "peer"), ("channel", "region")))
        self.assertEqual(reference(case, []), Verdict("review", "no applicable rule"))
        manual = Rule("check", "exchange", "review")
        self.assertEqual(reference(case, tiers([manual])), Verdict("review", "manual rule", ("check",)))

    def test_bucket_selection_includes_unknowns_on_both_sides_of_an_edit(self):
        cases = [
            Case("west", "exchange", "2027-01-01", {"region": "west"}),
            Case("east", "exchange", "2027-01-02", {"region": "east"}),
            Case("unknown", "exchange", "2027-01-02", {}),
            Case("other-day", "exchange", "2027-01-03", {}),
            Case("other-kind", "cancellation", "2027-01-01", {}),
        ]
        buckets = Buckets({c.key: c for c in cases})
        old = Rule("exception", "exchange", "accept", {"region": "west", "new": "yes"},
                   start="2027-01-01", end="2027-01-02")
        new = replace(old, when={"region": "east", "new": "yes"})
        self.assertEqual(buckets.scope(old), {"west", "unknown"})
        self.assertEqual(buckets.affected({"exception": old}, {"exception": new}),
                         {"west", "east", "unknown"})

    def test_both_workflows_and_ledger_agree_through_broad_change(self):
        report = run(800, rounds=2)
        steps = report["steps"]
        self.assertTrue(all(row["parity"] for row in steps.values()))
        waiver = steps["insert_waiver"]
        self.assertEqual(set(waiver["owners"]), {"agent-1", "agent-2"})
        self.assertGreater(waiver["repair"], 0)
        self.assertGreater(waiver["review"], 0)
        self.assertLess(waiver["candidates"]["indexed"], 800)
        self.assertGreater(steps["move_waiver"]["unchanged_candidates"]["indexed"], 0)
        accepted = steps["retail_exception"]["repair"]
        self.assertGreater(accepted, 0)
        self.assertEqual(steps["corroborate"]["evidence"], accepted)
        self.assertEqual(steps["corroborate"]["outcome_changes"], 0)
        self.assertEqual(steps["conflict"]["review"], accepted)
        self.assertEqual(steps["remove_exceptions"]["repair"], accepted)
        self.assertGreater(steps["expire_waiver"]["repair"], 0)
        self.assertEqual(steps["broad"]["outcome_changes"], 800)
        self.assertEqual(steps["broad"]["candidates"], {
            "full": 800, "indexed": 800, "preview": 800, "approve": 800})
