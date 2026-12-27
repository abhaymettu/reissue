"""Verification suite for the shipment-manifest draft-reuse study."""

from __future__ import annotations

import unittest

from .study import (
    measure_client_vs_shared_loc,
    run_omission_safety_probes,
    run_paired_workload,
)


class DraftReuseTests(unittest.TestCase):
    def test_zero_stale_reuse_across_all_three_main_systems(self):
        # Verifies startup, v1 edits, policy cutover, v2 conditional reads, v3 retired deps, and disk restart
        # against independent fresh_evaluate on every order.
        res = run_paired_workload(
            label="smoke_mixed",
            count=120,
            international_ratio=0.5,
            rounds=2,
        )
        steps = res["steps"]
        # Auto-tracked matches clean explicit deps on v1 edits, policy cutover, and v3 retired dep;
        # on v2 deploy, auto-tracked conservatively reruns the updated customs function on US domestic
        # orders too (because function identity changed), whereas clean explicit hand-kept tag 1 for US.
        self.assertEqual(steps["reissue_auto"]["v1_edits"], steps["rival_explicit_clean"]["v1_edits"])
        self.assertEqual(steps["reissue_auto"]["policy_cutover"], steps["rival_explicit_clean"]["policy_cutover"])
        self.assertEqual(steps["reissue_auto"]["v3_code_rev_and_edits"], steps["rival_explicit_clean"]["v3_code_rev_and_edits"])
        self.assertLess(
            steps["reissue_auto"]["ongoing_total"],
            steps["rival_whole_draft"]["ongoing_total"],
        )

    def test_omission_probes_expose_real_stale_and_overbroad_faults(self):
        probes = run_omission_safety_probes(count=180)
        self.assertEqual(probes["auto_tracked_reference"]["stale_drafts_right_after_v2_deploy"], 0)
        self.assertEqual(probes["auto_tracked_reference"]["stale_drafts_after_v2_live_edits"], 0)
        # Fault A: missing conditional read causes silent stale drafts after live v2 edits (even after deploy flush!)
        self.assertEqual(probes["A_missing_v2_conditional_reads"]["stale_drafts_right_after_v2_deploy"], 0)
        self.assertGreater(probes["A_missing_v2_conditional_reads"]["stale_drafts_after_v2_live_edits"], 0)
        # Fault B: missed deploy version bump causes immediate stale drafts after v2 deploy
        self.assertGreater(probes["B_missed_deploy_version_bump"]["stale_drafts_right_after_v2_deploy"], 0)
        # Fault C: coarse overbroad key causes excessive customs recomputation on unrelated postal_code edits
        self.assertGreater(
            probes["C_coarse_overbroad_dep_key"]["v1_unrelated_edit_steps"].get("customs", 0),
            probes["auto_tracked_reference"]["v1_unrelated_edit_steps"].get("customs", 0),
        )
        # Fault D: forgetting to retire service_level in v3 causes excessive packing recomputation on enterprise orders
        self.assertGreater(
            probes["D_forgot_retire_v3_dep"]["v3_edit_steps_after_deploy"].get("packing", 0),
            probes["auto_tracked_reference"]["v3_edit_steps_after_deploy"].get("packing", 0),
        )

    def test_loc_accounting_separates_client_and_shared(self):
        loc = measure_client_vs_shared_loc()
        self.assertLess(
            loc["client_workflow_code_loc"]["reissue_auto_client_specs_v1_v2_v3"],
            loc["client_workflow_code_loc"]["rival_explicit_clean_client_v1_v2_v3"],
        )
        self.assertEqual(loc["manual_dependency_maintenance"]["reissue_auto"]["manual_dep_functions"], 0)
        self.assertGreater(loc["manual_dependency_maintenance"]["rival_explicit_clean"]["manual_dep_functions"], 0)


if __name__ == "__main__":
    unittest.main()
