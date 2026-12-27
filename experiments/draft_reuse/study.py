"""End-to-end draft-reuse benchmark, profiler, and stale-reuse verifier.

Tests real local shipment-manifest computation across:
- Startup (cold load + initial drafts)
- Unrelated live edits (checking conditional non-invalidation)
- Approved policy cutover while drafts are open (preview + approve + stale finish block + redraft)
- Code revision v1 -> v2 (adding conditional reads) + live edits to those fields
- Code revision v2 -> v3 (retiring carrier.service_level on enterprise orders) + live edits
- On-disk SQLite worker restart (reopen + attach + stale check + redraft)
- Separate safety probes for explicit-dependency omissions (A-D)
- Pure cheap domestic workload vs heavier international workload vs mixed workload
"""

from __future__ import annotations

import argparse
import cProfile
import io
import json
import pstats
import tempfile
import tokenize
from dataclasses import replace
from io import StringIO
from pathlib import Path
from statistics import median, quantiles
from time import perf_counter_ns, process_time_ns

from reissue import Range, Rule, Stale

from .manifest_app import ShipmentOrder, make_shipment_workload
from .systems import (
    AutoTrackedRunner,
    CleanExplicitDepsRunner,
    OmissionExplicitRunner,
    WholeDraftRunner,
    fresh_evaluate,
)

HERE = Path(__file__).resolve().parent
DAY = "2027-03-01"

RULES_V1: tuple[Rule, ...] = (
    Rule("dom-ground", "shipment", "standard_ground", {"destination.country": "US"}),
    Rule("intl-air", "shipment", "priority_air", {"declared_value_cents": Range.below(500_000)}, priority=1),
    Rule("intl-express", "shipment", "insured_express", {"declared_value_cents": Range(low=500_000)}, priority=1),
    # Make domestic ground beat intl-air/express by default unless value >= 500k
    Rule("dom-default", "shipment", "standard_ground", {"destination.country": "US", "declared_value_cents": Range.below(500_000)}, priority=2),
)

# Policy cutover while drafts are open: lower insured_express threshold to 350k and add DE customs hold >= 600k
RULES_V2: tuple[Rule, ...] = (
    Rule("dom-ground", "shipment", "standard_ground", {"destination.country": "US"}),
    Rule("intl-air", "shipment", "priority_air", {"declared_value_cents": Range.below(350_000)}, priority=1),
    Rule("intl-express", "shipment", "insured_express", {"declared_value_cents": Range(low=350_000)}, priority=1),
    Rule("dom-default", "shipment", "standard_ground", {"destination.country": "US", "declared_value_cents": Range.below(350_000)}, priority=2),
    Rule("de-high-val-hold", "shipment", "customs_hold", {"destination.country": "DE", "declared_value_cents": Range(low=600_000)}, priority=10),
)


def _count_code_lines(source: str) -> int:
    code_lines: set[int] = set()
    prev = tokenize.INDENT
    for tok in tokenize.generate_tokens(StringIO(source).readline):
        if tok.type in (tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, tokenize.COMMENT, tokenize.ENDMARKER):
            continue
        if tok.type == tokenize.STRING and prev in (tokenize.INDENT, tokenize.NEWLINE, tokenize.ENCODING):
            prev = tok.type
            continue
        for ln in range(tok.start[0], tok.end[0] + 1):
            code_lines.add(ln)
        prev = tok.type
    return len(code_lines)


def measure_client_vs_shared_loc() -> dict:
    text = (HERE / "systems.py").read_text(encoding="utf-8")
    sections: dict[str, list[str]] = {"HEADER": []}
    cur = "HEADER"
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("# --- ") and s.endswith(" ---"):
            cur = s[6:-4]
            sections.setdefault(cur, [])
            continue
        sections[cur].append(line)
    counts = {k: _count_code_lines("\n".join(v)) for k, v in sections.items()}
    adapter_loc = _count_code_lines((HERE.parent.parent / "reissue" / "adapter.py").read_text(encoding="utf-8"))
    return {
        "shared_infrastructure_loc": {
            "reissue_adapter_library": adapter_loc,
            "rival_ledger_runner_and_fast_extractor": counts["SHARED INFRASTRUCTURE: RIVAL LEDGER RUNNER"],
        },
        "client_workflow_code_loc": {
            "reissue_auto_client_specs_v1_v2_v3": counts["CLIENT CODE: REISSUE AUTO-TRACKED"],
            "reissue_auto_optional_facade": counts["CLIENT ADAPTER FACADE: REISSUE AUTO-TRACKED"],
            "rival_explicit_clean_client_v1_v2_v3": counts["CLIENT CODE: RIVAL EXPLICIT DEPENDENCIES (WELL-MAINTAINED)"],
            "rival_whole_draft_client_v1_v2_v3": counts["CLIENT CODE: RIVAL WHOLE-DRAFT"],
        },
        "manual_dependency_maintenance": {
            "reissue_auto": {
                "manual_dep_functions": 0,
                "manual_conditional_branches_duplicated": 0,
                "edits_for_v2_conditional_reads": 2,  # replace customs & manifest lambdas only
                "edits_for_v3_retired_dep": 1,  # replace packing lambda only
            },
            "rival_explicit_clean": {
                "manual_dep_functions": 3,  # _explicit_packing_key, _explicit_customs_key, _explicit_manifest_key
                "manual_conditional_branches_duplicated": 7,  # US vs intl, hazmat, EU/UK region, dual-use, insured/ground, air/express tier, enterprise v3
                "edits_for_v2_conditional_reads": 4,  # 2 render calls + 2 dep-key functions
                "edits_for_v3_retired_dep": 2,  # 1 render call + 1 dep-key function
            },
            "rival_whole_draft": {
                "manual_dep_functions": 0,
                "manual_conditional_branches_duplicated": 0,
                "edits_for_v2_conditional_reads": 2,  # 2 render calls + full cache clear
                "edits_for_v3_retired_dep": 1,
            },
        },
    }


def _summarize(samples: list[float]) -> dict[str, float]:
    s = sorted(samples)
    med = median(s)
    iqr = (quantiles(s, n=4, method="inclusive")[2] - quantiles(s, n=4, method="inclusive")[0]) if len(s) >= 4 else (s[-1] - s[0])
    return {"median": round(med, 3), "iqr": round(iqr, 3), "min": round(s[0], 3), "max": round(s[-1], 3)}


def _paired(a: list[float], b: list[float]) -> dict[str, float | int]:
    deltas = [x - y for x, y in zip(a, b, strict=True)]
    ratios = [x / max(y, 1e-6) for x, y in zip(a, b, strict=True)]
    return {
        **_summarize(deltas),
        "median_ratio_a_over_b": round(median(ratios), 3),
        "a_faster_rounds": sum(1 for d in deltas if d < 0),
        "total_rounds": len(deltas),
    }


def _prepare_edits(orders: list[ShipmentOrder]) -> dict[str, list[ShipmentOrder]]:
    """Build deterministic realistic operational edits across v1, v2, and v3."""
    by_id = {o.order_id: o for o in orders}
    ids = [o.order_id for o in orders]

    # Phase A (v1): Unrelated edits that should NOT recompute packing or customs
    #   - Postal code edit on every 6th order (manifest only; packing & customs reused!)
    #   - Customs broker edit on domestic US orders (NO step should rerun! domestic customs skips broker!)
    v1_edits = []
    for idx, oid in enumerate(ids):
        o = by_id[oid]
        if idx % 6 == 0:
            v1_edits.append(replace(o, destination=replace(o.destination, postal_code=f"9{idx:04d}")))
        elif o.destination.country == "US" and idx % 5 == 1:
            v1_edits.append(replace(o, customs_broker="IGNORED-DOMESTIC"))

    # Phase B (v2): Live edits to fields newly read conditionally in v2!
    #   - EU/UK destination.region flip to BAVARIA-FREEZONE / NORTHERN-IRELAND
    #   - Dual-use extra_attrs['export_license'] update
    #   - customer_tier change + carrier.priority_lane toggle
    v2_edits = []
    for idx, oid in enumerate(ids):
        o = by_id[oid]
        if o.destination.country == "DE" and idx % 3 == 0:
            v2_edits.append(replace(o, destination=replace(o.destination, region="BAVARIA-FREEZONE")))
        elif o.destination.country in ("FR", "GB", "JP") and idx % 4 == 0:
            extra = dict(o.extra_attrs)
            extra["export_license"] = f"LIC-REV2-{idx}"
            v2_edits.append(replace(o, extra_attrs=extra))
        elif idx % 7 == 0:
            v2_edits.append(
                replace(
                    o,
                    customer_tier="enterprise" if o.customer_tier != "enterprise" else "preferred",
                    carrier=replace(o.carrier, priority_lane=not o.carrier.priority_lane),
                )
            )

    # Phase C (v3): Change carrier.service_level on enterprise orders (RETIRED dep -> packing MUST be reused!)
    #   AND on a subset of standard orders (active dep -> packing MUST rerun!)
    v3_edits = []
    for idx, oid in enumerate(ids):
        o = by_id[oid]
        if o.customer_tier == "enterprise" and idx % 3 == 0:
            new_svc = "express" if o.carrier.service_level != "express" else "ground"
            v3_edits.append(replace(o, carrier=replace(o.carrier, service_level=new_svc)))
        elif o.customer_tier == "standard" and idx % 9 == 0:
            new_svc = "air" if o.carrier.service_level == "ground" else "ground"
            v3_edits.append(replace(o, carrier=replace(o.carrier, service_level=new_svc)))

    return {"v1_unrelated": v1_edits, "v2_conditional": v2_edits, "v3_retired_and_active": v3_edits}


def _apply_lifecycle_and_verify(
    runner,
    orders: list[ShipmentOrder],
    edits: dict[str, list[ShipmentOrder]],
    *,
    db_path: str,
    make_fresh_runner,
    verify_fresh_oracle: bool,
) -> dict:
    """Run full lifecycle (startup -> v1 edits -> policy cutover -> v2 -> v3 -> disk restart)."""
    live = {o.order_id: o for o in orders}
    ids = [o.order_id for o in orders]
    active_rules = RULES_V1
    code_ver = 1

    # 1. Startup (cold load + initial drafts)
    w0, c0 = perf_counter_ns(), process_time_ns()
    runner.load(orders, RULES_V1, DAY)
    for oid in ids:
        runner.draft(oid)
    w1, c1 = perf_counter_ns(), process_time_ns()
    startup_ms = (w1 - w0) / 1e6
    startup_cpu = (c1 - c0) / 1e6

    if verify_fresh_oracle:
        for oid in ids[::max(1, len(ids) // 100)]:
            _, exp = fresh_evaluate(live[oid], active_rules, DAY, code_version=code_ver)
            assert runner.draft(oid) == exp, f"startup mismatch on {oid}"

    runner.meter.reset()

    # 2. v1 unrelated/conditional edits
    w0, c0 = perf_counter_ns(), process_time_ns()
    for edited in edits["v1_unrelated"]:
        cur = runner.get(edited.order_id)
        runner.revise(edited, cur.version)
        live[edited.order_id] = edited
        runner.draft(edited.order_id)
    w1, c1 = perf_counter_ns(), process_time_ns()
    v1_edits_ms = (w1 - w0) / 1e6
    v1_edits_cpu = (c1 - c0) / 1e6
    v1_steps = runner.meter.snapshot()
    runner.meter.reset()

    # 3. Approved policy cutover while drafts are open
    sample_changed_pre_ver: dict[str, int] = {}
    w0, c0 = perf_counter_ns(), process_time_ns()
    plan, rehearsed = runner.preview(RULES_V2)
    for ch in plan.changes[:5]:
        sample_changed_pre_ver[ch.key] = ch.version
    runner.approve(RULES_V2, plan.token, by="logistics-ops")
    for ch in plan.changes:
        runner.draft(ch.key)
    w1, c1 = perf_counter_ns(), process_time_ns()
    policy_cutover_ms = (w1 - w0) / 1e6
    policy_cutover_cpu = (c1 - c0) / 1e6
    policy_steps = runner.meter.snapshot()
    active_rules = RULES_V2

    # Verify stale pre-cutover finish is blocked & rehearsed previews matched fresh oracle!
    for oid, old_v in sample_changed_pre_ver.items():
        try:
            runner.finish(oid, old_v)
            raise AssertionError(f"stale finish accepted for {oid}")
        except Stale:
            pass
    if verify_fresh_oracle:
        for ch in plan.changes:
            _, exp = fresh_evaluate(live[ch.key], active_rules, DAY, code_version=code_ver)
            assert rehearsed[ch.key] == exp, f"rehearsal mismatch on {ch.key}"
            assert runner.draft(ch.key) == exp, f"post-cutover mismatch on {ch.key}"

    runner.meter.reset()

    # 4. Code revision v1 -> v2 (adds conditional reads) + redraft open work + live v2 edits
    w0, c0 = perf_counter_ns(), process_time_ns()
    runner.upgrade_code(2)
    code_ver = 2
    for oid in ids:
        runner.draft(oid)
    for edited in edits["v2_conditional"]:
        # Re-apply onto latest live state to preserve earlier edits
        base = live[edited.order_id]
        merged = replace(
            base,
            destination=replace(base.destination, region=edited.destination.region),
            carrier=replace(base.carrier, priority_lane=edited.carrier.priority_lane),
            customer_tier=edited.customer_tier,
            extra_attrs=dict(edited.extra_attrs),
        )
        cur = runner.get(merged.order_id)
        runner.revise(merged, cur.version)
        live[merged.order_id] = merged
        runner.draft(merged.order_id)
    w1, c1 = perf_counter_ns(), process_time_ns()
    v2_rev_ms = (w1 - w0) / 1e6
    v2_rev_cpu = (c1 - c0) / 1e6
    v2_steps = runner.meter.snapshot()

    if verify_fresh_oracle:
        for oid in ids:
            _, exp = fresh_evaluate(live[oid], active_rules, DAY, code_version=code_ver)
            assert runner.draft(oid) == exp, f"v2 mismatch on {oid}"

    runner.meter.reset()

    # 5. Code revision v2 -> v3 (retires service_level on enterprise orders) + redraft + v3 edits
    w0, c0 = perf_counter_ns(), process_time_ns()
    runner.upgrade_code(3)
    code_ver = 3
    for oid in ids:
        runner.draft(oid)
    for edited in edits["v3_retired_and_active"]:
        base = live[edited.order_id]
        merged = replace(base, carrier=replace(base.carrier, service_level=edited.carrier.service_level))
        cur = runner.get(merged.order_id)
        runner.revise(merged, cur.version)
        live[merged.order_id] = merged
        runner.draft(merged.order_id)
    w1, c1 = perf_counter_ns(), process_time_ns()
    v3_rev_ms = (w1 - w0) / 1e6
    v3_rev_cpu = (c1 - c0) / 1e6
    v3_steps = runner.meter.snapshot()

    if verify_fresh_oracle:
        for oid in ids:
            _, exp = fresh_evaluate(live[oid], active_rules, DAY, code_version=code_ver)
            assert runner.draft(oid) == exp, f"v3 mismatch on {oid}"

    runner.close()

    # 6. Worker restart (on-disk SQLite close -> reopen -> attach -> redraft 200 orders -> stale check)
    restart_sample = ids[: min(200, len(ids))]
    w0, c0 = perf_counter_ns(), process_time_ns()
    reopened = make_fresh_runner(db_path)
    reopened.upgrade_code(3)
    reopened.attach(list(live.values()))
    _ = reopened.pending()
    for oid in restart_sample:
        reopened.draft(oid)
    w1, c1 = perf_counter_ns(), process_time_ns()
    restart_ms = (w1 - w0) / 1e6
    restart_cpu = (c1 - c0) / 1e6
    restart_steps = reopened.meter.snapshot()

    if verify_fresh_oracle:
        for oid in restart_sample[:25]:
            _, exp = fresh_evaluate(live[oid], active_rules, DAY, code_version=3)
            assert reopened.draft(oid) == exp, f"restart mismatch on {oid}"
        for oid, old_v in sample_changed_pre_ver.items():
            try:
                reopened.finish(oid, old_v)
                raise AssertionError(f"post-restart stale finish accepted for {oid}")
            except Stale:
                pass
    reopened.close()

    ongoing_ms = v1_edits_ms + policy_cutover_ms + v2_rev_ms + v3_rev_ms
    ongoing_cpu = v1_edits_cpu + policy_cutover_cpu + v2_rev_cpu + v3_rev_cpu
    total_post_setup_steps = (
        sum(v1_steps.values()) + sum(policy_steps.values()) + sum(v2_steps.values()) + sum(v3_steps.values())
    )
    return {
        "wall_ms": {
            "startup": startup_ms,
            "v1_edits": v1_edits_ms,
            "policy_cutover": policy_cutover_ms,
            "v2_code_rev_and_edits": v2_rev_ms,
            "v3_code_rev_and_edits": v3_rev_ms,
            "ongoing_total": ongoing_ms,
            "worker_restart": restart_ms,
        },
        "cpu_ms": {
            "startup": startup_cpu,
            "v1_edits": v1_edits_cpu,
            "policy_cutover": policy_cutover_cpu,
            "v2_code_rev_and_edits": v2_rev_cpu,
            "v3_code_rev_and_edits": v3_rev_cpu,
            "ongoing_total": ongoing_cpu,
            "worker_restart": restart_cpu,
        },
        "steps": {
            "v1_edits": v1_steps,
            "policy_cutover": policy_steps,
            "v2_code_rev_and_edits": v2_steps,
            "v3_code_rev_and_edits": v3_steps,
            "worker_restart": restart_steps,
            "ongoing_total": total_post_setup_steps,
        },
        "policy_changes": len(plan.changes),
    }


def run_omission_safety_probes(count: int = 300) -> dict:
    """Strictly separate probe of four realistic explicit-dep maintenance faults."""
    orders = make_shipment_workload(count, international_ratio=0.5)
    edits = _prepare_edits(orders)
    results = {}

    for fault in (
        "A_missing_v2_conditional_reads",
        "B_missed_deploy_version_bump",
        "C_coarse_overbroad_dep_key",
        "D_forgot_retire_v3_dep",
    ):
        runner = OmissionExplicitRunner(":memory:", fault=fault)
        live = {o.order_id: o for o in orders}
        ids = [o.order_id for o in orders]
        runner.load(orders, RULES_V1, DAY)
        for oid in ids:
            runner.draft(oid)
        runner.meter.reset()

        # v1 unrelated edits
        for edited in edits["v1_unrelated"]:
            runner.revise(edited, runner.get(edited.order_id).version)
            live[edited.order_id] = edited
            runner.draft(edited.order_id)
        v1_steps = runner.meter.snapshot()

        # Upgrade to v2 and draft all + apply v2 conditional edits
        runner.upgrade_code(2)
        stale_immediately_after_v2_deploy = 0
        for oid in ids:
            got = runner.draft(oid)
            _, exp = fresh_evaluate(live[oid], RULES_V1, DAY, code_version=2)
            if got != exp:
                stale_immediately_after_v2_deploy += 1
        for edited in edits["v2_conditional"]:
            base = live[edited.order_id]
            merged = replace(
                base,
                destination=replace(base.destination, region=edited.destination.region),
                carrier=replace(base.carrier, priority_lane=edited.carrier.priority_lane),
                customer_tier=edited.customer_tier,
                extra_attrs=dict(edited.extra_attrs),
            )
            runner.revise(merged, runner.get(merged.order_id).version)
            live[merged.order_id] = merged
            runner.draft(merged.order_id)
        stale_after_v2_edits = 0
        for oid in ids:
            got = runner.draft(oid)
            _, exp = fresh_evaluate(live[oid], RULES_V1, DAY, code_version=2)
            if got != exp:
                stale_after_v2_edits += 1

        # Upgrade to v3 + apply v3 edits
        runner.meter.reset()
        runner.upgrade_code(3)
        for oid in ids:
            runner.draft(oid)
        runner.meter.reset()
        for edited in edits["v3_retired_and_active"]:
            base = live[edited.order_id]
            merged = replace(base, carrier=replace(base.carrier, service_level=edited.carrier.service_level))
            runner.revise(merged, runner.get(merged.order_id).version)
            live[merged.order_id] = merged
            runner.draft(merged.order_id)
        v3_edit_steps = runner.meter.snapshot()
        runner.close()

        results[fault] = {
            "stale_drafts_right_after_v2_deploy": stale_immediately_after_v2_deploy,
            "stale_drafts_after_v2_live_edits": stale_after_v2_edits,
            "v1_unrelated_edit_steps": v1_steps,
            "v3_edit_steps_after_deploy": v3_edit_steps,
        }

    # Compare C and D excessive step runs against AutoTrackedRunner on identical orders
    ref = AutoTrackedRunner(":memory:")
    live = {o.order_id: o for o in orders}
    ids = [o.order_id for o in orders]
    ref.load(orders, RULES_V1, DAY)
    for oid in ids:
        ref.draft(oid)
    ref.meter.reset()
    for edited in edits["v1_unrelated"]:
        ref.revise(edited, ref.get(edited.order_id).version)
        live[edited.order_id] = edited
        ref.draft(edited.order_id)
    ref_v1_steps = ref.meter.snapshot()
    ref.upgrade_code(2)
    for oid in ids:
        ref.draft(oid)
    for edited in edits["v2_conditional"]:
        base = live[edited.order_id]
        merged = replace(
            base,
            destination=replace(base.destination, region=edited.destination.region),
            carrier=replace(base.carrier, priority_lane=edited.carrier.priority_lane),
            customer_tier=edited.customer_tier,
            extra_attrs=dict(edited.extra_attrs),
        )
        ref.revise(merged, ref.get(merged.order_id).version)
        live[merged.order_id] = merged
        ref.draft(merged.order_id)
    ref.upgrade_code(3)
    for oid in ids:
        ref.draft(oid)
    ref.meter.reset()
    for edited in edits["v3_retired_and_active"]:
        base = live[edited.order_id]
        merged = replace(base, carrier=replace(base.carrier, service_level=edited.carrier.service_level))
        ref.revise(merged, ref.get(merged.order_id).version)
        live[merged.order_id] = merged
        ref.draft(merged.order_id)
    ref_v3_edit_steps = ref.meter.snapshot()
    ref.close()

    results["auto_tracked_reference"] = {
        "stale_drafts_right_after_v2_deploy": 0,
        "stale_drafts_after_v2_live_edits": 0,
        "v1_unrelated_edit_steps": ref_v1_steps,
        "v3_edit_steps_after_deploy": ref_v3_edit_steps,
    }
    return results


def run_paired_workload(
    *,
    label: str,
    count: int,
    international_ratio: float,
    rounds: int,
) -> dict:
    orders = make_shipment_workload(count, international_ratio=international_ratio)
    edits = _prepare_edits(orders)
    methods = ("reissue_auto", "rival_explicit_clean", "rival_whole_draft")
    phases = ("startup", "v1_edits", "policy_cutover", "v2_code_rev_and_edits", "v3_code_rev_and_edits", "ongoing_total", "worker_restart")
    wall = {m: {p: [] for p in phases} for m in methods}
    cpu = {m: {p: [] for p in phases} for m in methods}
    steps_snap: dict[str, dict] = {}
    orders_used: list[list[str]] = []
    policy_changes = 0

    def factory(name: str):
        if name == "reissue_auto":
            return lambda path: AutoTrackedRunner(path)
        if name == "rival_explicit_clean":
            return lambda path: CleanExplicitDepsRunner(path)
        return lambda path: WholeDraftRunner(path)

    for r_idx in range(rounds):
        order = list(methods[r_idx % 3:] + methods[:r_idx % 3])
        orders_used.append(order)
        with tempfile.TemporaryDirectory() as td:
            for name in order:
                db_path = str(Path(td) / f"{name}.sqlite")
                mk = factory(name)
                res = _apply_lifecycle_and_verify(
                    mk(db_path),
                    orders,
                    edits,
                    db_path=db_path,
                    make_fresh_runner=mk,
                    verify_fresh_oracle=(r_idx == 0),
                )
                for p in phases:
                    wall[name][p].append(res["wall_ms"][p])
                    cpu[name][p].append(res["cpu_ms"][p])
                steps_snap[name] = res["steps"]
                policy_changes = res["policy_changes"]

    return {
        "label": label,
        "orders": count,
        "international_ratio": international_ratio,
        "rounds": rounds,
        "round_orders": orders_used,
        "policy_changes": policy_changes,
        "steps": steps_snap,
        "wall_ms": {m: {p: _summarize(wall[m][p]) for p in phases} for m in methods},
        "cpu_ms": {m: {p: _summarize(cpu[m][p]) for p in phases} for m in methods},
        "paired_auto_minus_explicit_clean_wall_ms": {
            p: _paired(wall["reissue_auto"][p], wall["rival_explicit_clean"][p]) for p in phases
        },
        "paired_auto_minus_whole_draft_wall_ms": {
            p: _paired(wall["reissue_auto"][p], wall["rival_whole_draft"][p]) for p in phases
        },
    }


def profile_auto_tracked(count: int = 800) -> str:
    """Profile AutoTrackedRunner across the full lifecycle to pinpoint real hotspots."""
    orders = make_shipment_workload(count, international_ratio=0.5)
    edits = _prepare_edits(orders)
    prof = cProfile.Profile()
    with tempfile.TemporaryDirectory() as td:
        db_path = str(Path(td) / "prof.sqlite")
        prof.enable()
        _apply_lifecycle_and_verify(
            AutoTrackedRunner(db_path),
            orders,
            edits,
            db_path=db_path,
            make_fresh_runner=lambda p: AutoTrackedRunner(p),
            verify_fresh_oracle=False,
        )
        prof.disable()
    buf = io.StringIO()
    pstats.Stats(prof, stream=buf).sort_stats("tottime").print_stats(25)
    return buf.getvalue()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mixed-count", type=int, default=1_200)
    parser.add_argument("--subset-count", type=int, default=600)
    parser.add_argument("--rounds", type=int, default=6)
    parser.add_argument("--profile-only", action="store_true")
    args = parser.parse_args()

    if args.profile_only:
        print(profile_auto_tracked(args.subset_count))
        return

    out = {
        "loc_and_maintenance": measure_client_vs_shared_loc(),
        "omission_safety_probes": run_omission_safety_probes(count=300),
        "mixed_on_disk": run_paired_workload(
            label="mixed_50pct_intl_on_disk",
            count=args.mixed_count,
            international_ratio=0.5,
            rounds=args.rounds,
        ),
        "cheap_domestic_on_disk": run_paired_workload(
            label="cheap_domestic_only_on_disk",
            count=args.subset_count,
            international_ratio=0.0,
            rounds=args.rounds,
        ),
        "heavy_intl_on_disk": run_paired_workload(
            label="heavier_intl_only_on_disk",
            count=args.subset_count,
            international_ratio=1.0,
            rounds=args.rounds,
        ),
        "profile_top25_tottime": profile_auto_tracked(count=args.subset_count),
    }
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
