import unittest

from benchmarks.matched import ScanLedger, run, summarize
from benchmarks.replay import BASE, TODAY, revisions, workload


class MatchedTests(unittest.TestCase):
    def test_scan_excludes_completed_work(self):
        with ScanLedger() as db:
            db.load(workload(12), BASE, TODAY)
            case = db.pending()[2]
            db.finish(case.case.key, case.version)
            _, rules, day = next(revisions())
            plan = db.preview(rules, day)
            self.assertEqual(plan.candidates, 11)
            self.assertNotIn(case.case.key, [c.key for c in plan.changes])

    def test_sums_paired_rounds_before_taking_medians(self):
        def sample(times):
            return {"evaluations": {"selected": 1, "scan": 2},
                    "wall_ms": {"selected": times, "scan": times},
                    "cpu_ms": {"selected": times, "scan": times}}

        totals = summarize([sample([1, 2, 100]), sample([100, 2, 1])])
        self.assertEqual(totals["wall_ms"]["selected"], 101)
        self.assertEqual(totals["cpu_ms"]["scan"], 101)

    def test_same_cutovers_in_both_orders(self):
        result = run(200, rounds=2)
        self.assertTrue(result["parity"])
        self.assertEqual(result["first"], ["selected", "scan"])
        self.assertEqual(result["steps"]["broad"]["evaluations"], {"selected": 400, "scan": 400})
        totals = result["totals"]
        self.assertLess(totals["sparse"]["evaluations"]["selected"], 7 * 400)
        self.assertEqual(totals["sparse"]["evaluations"]["scan"], 7 * 400)
        self.assertEqual(totals["all"]["evaluations"]["scan"], 8 * 400)
        self.assertEqual(totals["setup_and_all"]["evaluations"]["scan"], 8 * 400 + 200)
