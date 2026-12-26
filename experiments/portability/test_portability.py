"""Verification suite for the Reissue portability experiment."""

from __future__ import annotations

import unittest
from dataclasses import dataclass, replace

from reissue import Case, Ledger, Rule, Stale, Verdict

from .benchmark_portability import (
    evaluate_losing_conditions,
    measure_static_effort,
    run_functional_scenario,
    run_scaled_benchmark,
)
from .bridge import OrgCompiler, StepContext, TeamSpec, TypedPipeline, flatten_facts
from .indexed_rival import IndexedRivalIntegration
from .oracle import FullReplayOracle, PolicyRule, RangePredicate, record_key
from .preexisting_app import HardwarePO, LineItem, StepMeter, VendorInfo
from .raw_reissue import RawReissueIntegration
from .reissue_bridge_integration import BridgedReissueIntegration
from .scenario import DAY_0, POLICY_M4_RANGES, POLICY_V1, curated_records


@dataclass(frozen=True)
class _Nested:
    a: int
    b: bool | None = None


@dataclass(frozen=True)
class _Dummy:
    key: str
    on: str
    owner: str
    flag: bool
    nested: _Nested
    items: tuple[int, ...]
    meta: dict[str, str | int | None]


class BridgeUnitTests(unittest.TestCase):
    def test_flatten_facts_handles_nested_none_bool_and_skips_sequences(self):
        rec = _Dummy(
            key="D1",
            on="2027-02-01",
            owner="u1",
            flag=True,
            nested=_Nested(a=42, b=None),
            items=(1, 2, 3),
            meta={"k1": "v1", "k2": None, "k3": 7},
        )
        facts = flatten_facts(
            rec,
            derived={"band": "high"},
            exclude=frozenset({"key", "on", "owner"}),
        )
        self.assertEqual(
            facts,
            {
                "flag": "true",
                "nested.a": "42",
                "meta.k1": "v1",
                "meta.k3": "7",
                "band": "high",
            },
        )
        self.assertNotIn("nested.b", facts)
        self.assertNotIn("meta.k2", facts)
        self.assertNotIn("items", facts)

    def test_tracked_pipeline_granular_nested_reads_bool_vs_int_and_branch_safety(self):
        calls: list[str] = []

        def leaf_a(ctx: StepContext) -> int:
            calls.append("leaf_a")
            return ctx.record.nested.a * 10

        def branch(ctx: StepContext) -> str:
            calls.append("branch")
            if ctx.record.flag:
                return f"on:{ctx.step('leaf_a')}:{ctx.record.meta.get('k1', 'absent')}"
            return f"off:{ctx.owner}:{','.join(ctx.rules)}"

        pipe = TypedPipeline("branch", {"leaf_a": leaf_a, "branch": branch})
        rec1 = _Dummy("D1", "2027-02-01", "u1", True, _Nested(a=2, b=None), (1,), {"k1": "x"})
        prop = Ledger()
        prop.load([Case("D1", "d", "2027-02-01", {"flag": "true"}, "u1")], [Rule("r1", "d", "ok")], "2027-02-01")
        p1 = prop.get("D1")

        r1 = pipe.render(rec1, p1, p1.verdict, remember=True)
        self.assertEqual(r1.value, "on:20:x")
        self.assertEqual(r1.ran, ("leaf_a", "branch"))

        # Changing unread nested.b must reuse BOTH steps!
        rec2 = replace(rec1, nested=_Nested(a=2, b=False))
        r2 = pipe.render(rec2, p1, p1.verdict, remember=True)
        self.assertEqual(r2.ran, ())
        self.assertEqual(set(r2.reused), {"leaf_a", "branch"})

        # Preview with different verdict does not pollute cache
        fake_v = Verdict("ok", "matched", ("r2",))
        r_prev = pipe.render(rec2, p1, fake_v, remember=False)
        self.assertEqual(r_prev.value, "on:20:x")

        # Changing meta['k1'] invalidates ONLY branch, reusing leaf_a
        rec3 = replace(rec2, meta={"k1": "y"})
        r3 = pipe.render(rec3, p1, p1.verdict, remember=True)
        self.assertEqual(r3.value, "on:20:y")
        self.assertEqual(r3.ran, ("branch",))
        self.assertEqual(r3.reused, ("leaf_a",))

        # Bool vs int strict equality check: int 1 must NOT equal bool True (reuses leaf_a!)
        rec_int = _Dummy("D1", "2027-02-01", "u1", 1, _Nested(a=2), (1,), {"k1": "y"})  # type: ignore[arg-type]
        r_int = pipe.render(rec_int, p1, p1.verdict, remember=True)
        self.assertEqual(r_int.ran, ("branch",))
        self.assertEqual(r_int.reused, ("leaf_a",))

        # Flipping flag to False switches branch without running leaf_a
        rec4 = replace(rec3, flag=False)
        r4 = pipe.render(rec4, p1, p1.verdict, remember=True)
        self.assertEqual(r4.value, "off:u1:r1")
        self.assertEqual(r4.ran, ("branch",))

        # Review clears cached draft and runs zero steps
        review_v = Verdict("review", "missing facts", ("r1",), ("x",))
        r_rev = pipe.render(rec4, p1, review_v, remember=True)
        self.assertIsNone(r_rev.value)
        self.assertEqual(r_rev.ran, ())
        prop.close()

    def test_replace_steps_reuses_unchanged_upstream_step(self):
        calls: list[str] = []

        def up(ctx: StepContext) -> int:
            calls.append("up")
            return ctx.record.nested.a + 1

        def down_v1(ctx: StepContext) -> str:
            calls.append("down_v1")
            return f"v1:{ctx.step('up')}"

        def down_v2(ctx: StepContext) -> str:
            calls.append("down_v2")
            return f"v2:{ctx.step('up')}:{ctx.record.flag}"

        pipe = TypedPipeline("down", {"up": up, "down": down_v1})
        rec = _Dummy("D1", "2027-02-01", "u1", False, _Nested(a=5), (), {})
        with Ledger() as db:
            db.load([Case("D1", "d", "2027-02-01", {}, "u1")], [Rule("r1", "d", "ok")], "2027-02-01")
            p = db.get("D1")
            r1 = pipe.render(rec, p, p.verdict, remember=True)
            self.assertEqual(r1.value, "v1:6")
            pipe.replace_steps({"down": down_v2})
            r2 = pipe.render(rec, p, p.verdict, remember=True)
            self.assertEqual(r2.value, "v2:6:False")
            self.assertEqual(r2.ran, ("down",))
            self.assertEqual(r2.reused, ("up",))
            # Flipping flag now invalidates down_v2 automatically while still reusing up!
            r3 = pipe.render(replace(rec, flag=True), p, p.verdict, remember=True)
            self.assertEqual(r3.value, "v2:6:True")
            self.assertEqual(r3.ran, ("down",))
            self.assertEqual(r3.reused, ("up",))


class PortabilityEndToEndTests(unittest.TestCase):
    def test_full_scenario_parity_and_failure_modes(self):
        res = run_functional_scenario()
        self.assertTrue(res["all_main_systems_oracle_parity"])
        # M1 minimal-projection raw Reissue diverges on preexisting unprojected fields (false reviews + degraded repairs)
        m1_div = res["m1_minimal_projection_divergences"]
        self.assertGreater(m1_div["total"], 0)
        self.assertGreater(m1_div["false_reviews_on_known_nonmatching"], 0)
        # M3 drifted manual_deps rival silently misses packet updates both without and WITH a deploy flush
        self.assertGreater(res["m3_drifted_manual_deps_missed_packets"], 0)
        self.assertEqual(res["m3_post_deploy_drifted_manual_deps_missed_packets"], 2)
        # M4 honest losing boundary: rival handles numeric range shift natively; Reissue rejects it
        m4 = res["m4_numeric_threshold_shift"]
        self.assertTrue(m4["rival_direct_policy_edit_parity"])
        self.assertEqual(m4["rival_cases_migrated"], 0)
        self.assertTrue(m4["raw_reissue_rejected_range_predicate"])
        self.assertTrue(m4["bridge_rejected_range_predicate"])
        self.assertGreater(m4["bridge_cases_migrated_workaround"], 0)
        self.assertTrue(m4["bridge_parity_after_migration"])
        # Bridge avoids excessive step executions compared to whole_draft rival and raw_reissue
        totals = res["total_post_setup_step_executions"]
        self.assertLess(totals["reissue_bridge"], totals["indexed_rival_whole_draft"])
        self.assertLess(totals["reissue_bridge"], totals["raw_reissue"])
        self.assertLessEqual(totals["reissue_bridge"], totals["indexed_rival_manual_deps"])

    def test_scaled_parity_and_losing_condition_gates(self):
        static_m = measure_static_effort()
        func_m = run_functional_scenario()
        scaled_m = run_scaled_benchmark(count=400, rounds=1)
        gates = evaluate_losing_conditions(static_m, func_m, scaled_m)
        for gate_name in (
            "G1_zero_missed_decisions_and_packets_M1_M3",
            "G2_team2_adaptation_smaller_than_rival_and_raw",
            "G3_total_outside_code_smaller_than_building_rival",
            "G4_fewer_manual_dependencies_than_both_rivals_and_raw",
            "G5_no_excessive_step_invalidations_vs_optimal_manual_deps",
            "G6_cutover_overhead_within_5x_of_rival",
        ):
            self.assertTrue(gates[gate_name]["passed"], f"Gate failed: {gate_name} -> {gates[gate_name]}")
        # Explicitly verify our honest M4 losing boundary holds
        self.assertTrue(gates["G7_honest_losing_boundary_M4_numeric_ranges"]["reissue_loses_M4"])
        self.assertTrue(gates["G7_honest_losing_boundary_M4_numeric_ranges"]["rival_wins_M4"])


if __name__ == "__main__":
    unittest.main()
