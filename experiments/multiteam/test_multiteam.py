"""Tests verifying the 3-team heterogeneous study (zero stale drafts, exact parity, LOC accounting)."""

from __future__ import annotations

import unittest

from experiments.multiteam.study import (
    ReissueAutoMultiTeam,
    RivalIndexedClean,
    RivalWholeDraft,
    _run_one_system,
    make_heterogeneous_workload,
    measure_multiteam_loc,
)


class MultiTeamStudyTests(unittest.TestCase):
    def test_zero_stale_drafts_and_exact_step_parity_across_all_three_teams(self):
        purchases, shipments, refunds = make_heterogeneous_workload(per_team=40)
        auto = _run_one_system(ReissueAutoMultiTeam, purchases, shipments, refunds, check_oracle=True)
        clean = _run_one_system(RivalIndexedClean, purchases, shipments, refunds, check_oracle=True)
        whole = _run_one_system(RivalWholeDraft, purchases, shipments, refunds, check_oracle=True)

        for name, res in (("auto", auto), ("clean", clean), ("whole", whole)):
            self.assertEqual(res["stale_drafts"], 0, name)
            self.assertTrue(res["stale_finish_blocked"], name)
        self.assertEqual(auto["changed_count"], clean["changed_count"])
        self.assertEqual(auto["changed_count"], whole["changed_count"])
        self.assertGreater(auto["changed_count"], 20)
        # Auto avoids recomputing upstream budget/packing/customs/balance on live_edits & policy_cutover
        self.assertLess(auto["ongoing_steps"], whole["ongoing_steps"])
        self.assertEqual(auto["steps"]["live_edits"], clean["steps"]["live_edits"])
        self.assertEqual(auto["steps"]["policy_cutover"], clean["steps"]["policy_cutover"])

    def test_multiteam_loc_accounting_shows_client_advantage(self):
        loc = measure_multiteam_loc()
        self.assertLess(loc["reissue_auto_3teams_client_loc"], loc["rival_indexed_clean_3teams_client_loc"])
        self.assertEqual(loc["manual_case_extractors"]["reissue_auto"], 0)
        self.assertEqual(loc["manual_case_extractors"]["rival_indexed_clean"], 3)
        self.assertEqual(loc["manual_dep_key_branches"]["reissue_auto"], 0)
        self.assertGreaterEqual(loc["manual_dep_key_branches"]["rival_indexed_clean"], 10)


if __name__ == "__main__":
    unittest.main()
