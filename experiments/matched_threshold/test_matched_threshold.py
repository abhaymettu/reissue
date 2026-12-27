"""Tests for the matched-threshold comparison study."""

from __future__ import annotations

import unittest

from .study import (
    measure_static_maintenance,
    run_awkward_boundaries_check,
    run_functional_and_mistakes,
    run_paired_benchmark,
)


class MatchedThresholdTests(unittest.TestCase):
    def test_awkward_boundaries_exact_parity_and_candidates(self):
        res = run_awkward_boundaries_check()
        self.assertTrue(res["all_awkward_boundaries_parity"])
        # 3 cases in [500_000, 749_999] + 4 cases missing integer amount_cents (missing-amt, str-tbd, str-digits, shadowed)
        self.assertEqual(res["transitions"]["shift_5k_to_7_5k"]["candidates"], 7)
        self.assertEqual(res["transitions"]["shift_5k_to_7_5k"]["changes"], 3)
        self.assertEqual(res["transitions"]["single_sided_to_int64_min"]["changes"], 0)
        # 3 outcome changes (min64, max64, zero) + 3 evidence updates (missing-amt, str-tbd, str-digits add exact-zero)
        self.assertEqual(res["transitions"]["shrink_extremes_by_one"]["changes"], 6)

    def test_functional_m1_to_m4c_disk_restart_and_m3_drift(self):
        res = run_functional_and_mistakes()
        self.assertTrue(res["oracle_parity_all_events_M1_to_M4c"])
        for name, info in res["disk_restart_verification"].items():
            self.assertTrue(info["stale_blocked_after_restart"], name)
            self.assertTrue(info["historical_preserved"], name)
            self.assertTrue(info["packet_matches_oracle"], name)
        # Matched rival manual_deps still suffers silent M3 drift even WITH deploy flush
        self.assertEqual(res["rival_manual_deps_post_deploy_m3_silent_stale_packets"], 2)
        # Reissue matches manual_deps step count and beats whole_draft
        steps = res["curated_total_post_setup_steps"]
        self.assertEqual(steps["reissue_native"], steps["rival_matched_manual_deps"])
        self.assertLess(steps["reissue_native"], steps["rival_matched_whole_draft"])

    def test_static_maintenance_and_small_paired_benchmark(self):
        static_m = measure_static_maintenance()
        self.assertEqual(static_m["manual_dependency_sites"]["reissue_native"], 0)
        self.assertLess(static_m["per_workflow_and_coordinator_loc"]["reissue_native"]["team2_marketing"], 35)
        self.assertGreater(static_m["shared_engine_loc_team_must_build_and_own"]["rival_matched_range_diff_extension"], 50)
        self.assertGreater(static_m["shared_engine_loc_team_must_build_and_own"]["rival_matched_total_shared_engine"], 450)

        # Paired run on disk verifies identical candidate counts, real broad cutover, and valid paired stats
        paired = run_paired_benchmark(count=200, rounds=2, work_rounds=0, on_disk=True)
        self.assertGreaterEqual(paired["changes_by_cutover"]["M4c_broad_nearly_everyone"], 130)
        self.assertEqual(
            paired["post_setup_total_steps"]["reissue_native"],
            paired["post_setup_total_steps"]["rival_matched_manual_deps"],
        )
        self.assertLess(
            paired["post_setup_total_steps"]["reissue_native"],
            paired["post_setup_total_steps"]["rival_matched_whole_draft"],
        )
        self.assertGreater(paired["wall_ms"]["reissue_native"]["disk_restart"]["median"], 0.0)


if __name__ == "__main__":
    unittest.main()
