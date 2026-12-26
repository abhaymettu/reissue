"""Runnable portability benchmark and losing-condition evaluator.

Compares:
1. raw_reissue          (today's public Reissue API, no bridge)
2. indexed_rival        (strong SQLite indexed rules engine: whole_draft & manual_deps)
3. reissue_bridge       (minimal reusable bridge on top of reissue.Ledger)

All three are cross-checked against FullReplayOracle on identical observations,
missing-data and revision handling, concurrent cutover semantics, and four fair
maintenance changes (M1-M4).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import tokenize
from dataclasses import replace
from io import StringIO
from pathlib import Path
from statistics import median
from time import perf_counter_ns, process_time_ns

from reissue import NeedsReview, Stale

from .indexed_rival import IndexedRivalIntegration, RivalNeedsReview, RivalStale
from .oracle import FullReplayOracle, OracleVerdict, record_key
from .preexisting_app import HardwarePO, LineItem, MarketingPO
from .raw_reissue import RawReissueIntegration
from .reissue_bridge_integration import BridgedReissueIntegration
from .scenario import (
    DAY_0,
    DAY_EXPIRE,
    POLICY_M1,
    POLICY_M2,
    POLICY_M4_RANGES,
    POLICY_V1,
    POLICY_V2,
    POLICY_V3,
    POLICY_V3_CONFLICT,
    POLICY_V3_CORROB,
    curated_records,
    scaled_records,
)

HERE = Path(__file__).resolve().parent


# ---------------------------------------------------------------------------
# Static code & manual-dependency metrics
# ---------------------------------------------------------------------------


def _count_code_lines(source: str) -> int:
    """Count non-blank, non-comment, non-docstring physical lines via tokenize."""
    code_lines: set[int] = set()
    prev_toktype = tokenize.INDENT
    for tok in tokenize.generate_tokens(StringIO(source).readline):
        if tok.type in (
            tokenize.NL,
            tokenize.NEWLINE,
            tokenize.INDENT,
            tokenize.DEDENT,
            tokenize.COMMENT,
            tokenize.ENDMARKER,
        ):
            continue
        if tok.type == tokenize.STRING and prev_toktype in (tokenize.INDENT, tokenize.NEWLINE, tokenize.ENCODING):
            prev_toktype = tok.type
            continue
        for ln in range(tok.start[0], tok.end[0] + 1):
            code_lines.add(ln)
        prev_toktype = tok.type
    return len(code_lines)


def _split_sections(path: Path) -> dict[str, int]:
    """Measure non-blank/non-comment code lines per '# --- SECTION ---' marker."""
    text = path.read_text(encoding="utf-8")
    sections: dict[str, list[str]] = {"HEADER": []}
    current = "HEADER"
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("# --- ") and stripped.endswith(" ---"):
            current = stripped[6:-4]
            sections.setdefault(current, [])
            continue
        sections[current].append(line)
    return {name: _count_code_lines("\n".join(lines)) for name, lines in sections.items()}


def measure_static_effort() -> dict:
    raw = _split_sections(HERE / "raw_reissue.py")
    rival = _split_sections(HERE / "indexed_rival.py")
    bridge_lib = _count_code_lines((HERE / "bridge.py").read_text(encoding="utf-8"))
    bridged = _split_sections(HERE / "reissue_bridge_integration.py")
    reissue_core = sum(
        _count_code_lines((HERE.parent.parent / "reissue" / f).read_text(encoding="utf-8"))
        for f in ("model.py", "ledger.py", "workflow.py")
    )

    return {
        "reusable_library_loc": {
            "reissue_core_model_ledger_workflow": reissue_core,
            "bridge_mechanism": bridge_lib,
            "rival_custom_engine_team_must_build": rival["RIVAL ENGINE"],
        },
        "outside_team_integration_loc": {
            "raw_reissue": {
                "shared_glue": raw["SHARED GLUE"] + raw["COORDINATOR GLUE"],
                "team1_hardware": raw["TEAM 1: HARDWARE PROCUREMENT"],
                "team2_marketing": raw["TEAM 2: MARKETING PROCUREMENT"],
                "total_team_code": (
                    raw["SHARED GLUE"]
                    + raw["COORDINATOR GLUE"]
                    + raw["TEAM 1: HARDWARE PROCUREMENT"]
                    + raw["TEAM 2: MARKETING PROCUREMENT"]
                ),
            },
            "indexed_rival_whole_draft": {
                "engine_code": rival["RIVAL ENGINE"],
                "coordinator": rival["RIVAL COORDINATOR"],
                "team1_hardware": rival["TEAM 1: HARDWARE EXTRACT"] + rival["TEAM 1: HARDWARE WHOLE DRAFT"],
                "team2_marketing": rival["TEAM 2: MARKETING EXTRACT"] + rival["TEAM 2: MARKETING WHOLE DRAFT"],
                "total_including_engine": (
                    rival["RIVAL ENGINE"]
                    + rival["RIVAL COORDINATOR"]
                    + rival["TEAM 1: HARDWARE EXTRACT"]
                    + rival["TEAM 1: HARDWARE WHOLE DRAFT"]
                    + rival["TEAM 2: MARKETING EXTRACT"]
                    + rival["TEAM 2: MARKETING WHOLE DRAFT"]
                ),
                "adapters_only_if_engine_existed": (
                    rival["RIVAL COORDINATOR"]
                    + rival["TEAM 1: HARDWARE EXTRACT"]
                    + rival["TEAM 1: HARDWARE WHOLE DRAFT"]
                    + rival["TEAM 2: MARKETING EXTRACT"]
                    + rival["TEAM 2: MARKETING WHOLE DRAFT"]
                ),
            },
            "indexed_rival_manual_deps": {
                "engine_code": rival["RIVAL ENGINE"],
                "coordinator": rival["RIVAL COORDINATOR"],
                "team1_hardware": rival["TEAM 1: HARDWARE EXTRACT"] + rival["TEAM 1: HARDWARE MANUAL DEPS"],
                "team2_marketing": rival["TEAM 2: MARKETING EXTRACT"] + rival["TEAM 2: MARKETING MANUAL DEPS"],
                "total_including_engine": (
                    rival["RIVAL ENGINE"]
                    + rival["RIVAL COORDINATOR"]
                    + rival["TEAM 1: HARDWARE EXTRACT"]
                    + rival["TEAM 1: HARDWARE MANUAL DEPS"]
                    + rival["TEAM 2: MARKETING EXTRACT"]
                    + rival["TEAM 2: MARKETING MANUAL DEPS"]
                ),
                "adapters_only_if_engine_existed": (
                    rival["RIVAL COORDINATOR"]
                    + rival["TEAM 1: HARDWARE EXTRACT"]
                    + rival["TEAM 1: HARDWARE MANUAL DEPS"]
                    + rival["TEAM 2: MARKETING EXTRACT"]
                    + rival["TEAM 2: MARKETING MANUAL DEPS"]
                ),
            },
            "reissue_bridge": {
                "facade_wiring": bridged["BRIDGE INTEGRATION WRAPPER"],
                "team1_hardware": bridged["TEAM 1: HARDWARE PROCUREMENT"],
                "team2_marketing": bridged["TEAM 2: MARKETING PROCUREMENT"],
                "total_team_code": (
                    bridged["BRIDGE INTEGRATION WRAPPER"]
                    + bridged["TEAM 1: HARDWARE PROCUREMENT"]
                    + bridged["TEAM 2: MARKETING PROCUREMENT"]
                ),
            },
        },
        "manual_dependencies": {
            "raw_reissue": {
                "manual_field_serializers": 2,  # hardware_to_case, marketing_to_case (every field hand-listed)
                "manual_json_step_wrappers": 6,  # 3 per team due to Workflow str-only return
                "manual_outer_meta_cache": 1,  # owner & verdict.rules missing from Workflow.Inputs
                "manual_step_dep_tables": 0,  # Workflow traces fact/step reads
                "discrete_band_mappers": 2,  # amount_band, spend_band (needed because no range predicates)
                "total_manual_dependency_sites": 11,
            },
            "indexed_rival_whole_draft": {
                "manual_field_serializers": 2,  # hw_extract_index_fields, mkt_extract_index_fields
                "manual_json_step_wrappers": 0,
                "manual_outer_meta_cache": 0,
                "manual_step_dep_tables": 0,
                "discrete_band_mappers": 0,  # supports native range predicates
                "custom_engine_maintenance_surface": 1,  # team owns SQLite index/tx/token/version engine
                "total_manual_dependency_sites": 3,
            },
            "indexed_rival_manual_deps": {
                "manual_field_serializers": 2,
                "manual_json_step_wrappers": 0,
                "manual_outer_meta_cache": 0,
                "manual_step_dep_tables": 6,  # 3 step dep tuples per team must stay synced with app code
                "discrete_band_mappers": 0,
                "custom_engine_maintenance_surface": 1,
                "total_manual_dependency_sites": 9,
            },
            "reissue_bridge": {
                "manual_field_serializers": 0,  # flatten_facts projects all scalar/nested attrs automatically
                "manual_json_step_wrappers": 0,  # TrackedView + TypedPipeline calls preexisting typed funcs
                "manual_outer_meta_cache": 0,  # StepContext exposes key/on/owner/outcome/rules
                "manual_step_dep_tables": 0,  # TrackedView traces attribute/dict/step/meta reads automatically
                "discrete_band_mappers": 2,  # amount_band, spend_band still required by Reissue Rule.when
                "total_manual_dependency_sites": 2,
            },
        },
        "maintenance_edit_sites_by_change": {
            "M1_new_rule_on_preexisting_field": {
                "raw_reissue_minimal": "FAILS (missed invalidation) unless 2 manual serializers edited + cases revised",
                "raw_reissue_full": 0,
                "indexed_rival_whole_draft": 0,
                "indexed_rival_manual_deps": 0,
                "reissue_bridge": 0,
            },
            "M2_new_rule_on_wholly_new_field": {
                "raw_reissue_full": 0,
                "indexed_rival_whole_draft": 0,
                "indexed_rival_manual_deps": 0,
                "reissue_bridge": 0,
            },
            "M3_app_step_reads_new_fields": {
                "raw_reissue": 4,  # compliance_step, core_step, assemble_hw, core_step_mkt/assemble_mkt + full workflow flush
                "indexed_rival_whole_draft": 2,  # update function call sites + cache clear (recomputes quote/budget)
                "indexed_rival_manual_deps": 4,  # 2 call sites + 2 manual step-dep signatures (silent staleness if missed)
                "reissue_bridge": 2,  # swap only changed step lambdas; quote/budget stay cached; new reads auto-tracked
            },
            "M4_numeric_threshold_shift_5k_to_7_5k": {
                "raw_reissue": "LOSES: cannot express range in Rule.when; requires band-extractor edit + migrating all pending hardware cases",
                "indexed_rival": "WINS: 1 policy rule change with native RangePredicate; 0 adapter edits, 0 case migrations",
                "reissue_bridge": "LOSES: shares Reissue's exact-string Rule.when limit; requires band-extractor edit + migrate_kind('hardware_po')",
            },
        },
    }


# ---------------------------------------------------------------------------
# Parity & Functional Scenario Runner
# ---------------------------------------------------------------------------


def _as_oracle_verdict(v) -> OracleVerdict:
    return OracleVerdict(v.outcome, v.reason, tuple(v.rules), tuple(v.missing))


def _check_all_pending_and_packets(
    label: str,
    sys_name: str,
    system,
    oracle: FullReplayOracle,
    *,
    allow_mismatches: bool = False,
) -> dict[str, int]:
    missed_decisions = 0
    missed_packets = 0
    pending = {p.key if hasattr(p, "key") else p.case.key: p for p in system.pending()}
    expected_keys = {k for k in oracle.records if k not in oracle.closed}
    if set(pending) != expected_keys:
        raise AssertionError(f"{label} [{sys_name}]: pending key set mismatch")
    for k in sorted(expected_keys):
        actual_v = _as_oracle_verdict(pending[k].verdict)
        if actual_v != oracle.verdicts[k]:
            missed_decisions += 1
            if not allow_mismatches:
                raise AssertionError(
                    f"{label} [{sys_name}] {k}: decision expected {oracle.verdicts[k]}, got {actual_v}"
                )
        pkt = system.draft(k)
        exp_pkt = oracle.expected_packet(k)
        if pkt != exp_pkt:
            missed_packets += 1
            if not allow_mismatches:
                raise AssertionError(
                    f"{label} [{sys_name}] {k}: packet expected {exp_pkt}, got {pkt}"
                )
    return {"missed_decisions": missed_decisions, "missed_packets": missed_packets}


def _cutover_and_verify(label: str, sys_name: str, system, oracle: FullReplayOracle, rules, today=None):
    exp_changes = oracle.preview(rules, today)
    plan, rehearsed = system.preview(rules, today)
    actual_changes = {
        c.key: (c.owner, _as_oracle_verdict(c.before), _as_oracle_verdict(c.after), c.effect)
        for c in plan.changes
    }
    expected_map = {c.key: (c.owner, c.before, c.after, c.effect) for c in exp_changes}
    if actual_changes != expected_map:
        raise AssertionError(f"{label} [{sys_name}] preview mismatch:\nexp={expected_map}\ngot={actual_changes}")
    # Verify rehearsed packets match from-scratch oracle rendering for changed items
    for c in exp_changes:
        exp_pkt = (
            None
            if c.after.outcome == "review"
            else oracle.expected_packet(c.key)
            if c.after == oracle.verdicts[c.key]
            else None
        )
        # Recompute oracle packet directly under c.after:
        from .oracle import render_oracle_packet

        exp_rehearsed = render_oracle_packet(oracle.records[c.key], c.after, code_version=oracle.code_version)
        if rehearsed[c.key] != exp_rehearsed:
            raise AssertionError(
                f"{label} [{sys_name}] rehearsed packet mismatch for {c.key}: {rehearsed[c.key]} != {exp_rehearsed}"
            )
    system.approve(rules, plan.token, today, by="finance-ops")
    oracle.approve(rules, today)
    _check_all_pending_and_packets(label, sys_name, system, oracle)
    return {"candidates": plan.candidates, "changes": len(plan.changes)}


def run_functional_scenario() -> dict:
    """Run the complete operational + maintenance scenario (M1-M4) across all systems."""
    records = curated_records()
    rec_map = {record_key(r): r for r in records}

    oracle = FullReplayOracle()
    oracle.load(records, POLICY_V1, DAY_0)

    systems = {
        "raw_reissue": RawReissueIntegration(),
        "indexed_rival_whole_draft": IndexedRivalIntegration(mode="whole_draft"),
        "indexed_rival_manual_deps": IndexedRivalIntegration(mode="manual_deps", sync_deps_on_m3=True),
        "reissue_bridge": BridgedReissueIntegration(),
    }
    stale_errors = (Stale, RivalStale)
    review_errors = (NeedsReview, RivalNeedsReview)

    for sys in systems.values():
        sys.load(records, POLICY_V1, DAY_0)

    # Initial draft of all pending work
    for name, sys in systems.items():
        _check_all_pending_and_packets("initial", name, sys, oracle)

    # Early completion BEFORE Event 1 cutover (HW-102-DONE must remain historical!)
    for name, sys in systems.items():
        v = sys.get("HW-102-DONE").version
        sys.finish("HW-102-DONE", v)
    oracle.finish("HW-102-DONE")

    # Reset step meters AFTER initial setup so we measure post-setup work cleanly
    step_counts_by_phase: dict[str, dict[str, dict[str, int]]] = {}
    for sys in systems.values():
        sys.meter.reset()

    # --- EVENT 1: New exception outside prior reads + concurrent preview/approve + stale/review checks ---
    pre_v1_hw101 = {name: sys.get("HW-101").version for name, sys in systems.items()}

    # 1a. Preview V2, then finish an UNRELATED case (MKT-204-UNRELATED-FINISH) -> approval MUST succeed!
    previews_v2 = {name: sys.preview(POLICY_V2) for name, sys in systems.items()}
    for name, sys in systems.items():
        sys.finish("MKT-204-UNRELATED-FINISH", sys.get("MKT-204-UNRELATED-FINISH").version)
    oracle.finish("MKT-204-UNRELATED-FINISH")
    # 1b. Also test affected edit invalidating preview token (temporarily revise HW-101 tax, check Stale):
    for name, sys in systems.items():
        plan, _ = previews_v2[name]
        # Before approving, verify that editing an affected case rejects the old token on a scratch check?
        # Even better: actually revise HW-101's tax_rate_bps during preview, verify old token is rejected!
        hw101_tax = replace(rec_map["HW-101"], tax_rate_bps=600)
        sys.revise(hw101_tax, sys.get("HW-101").version)
        try:
            sys.approve(POLICY_V2, plan.token, by="finance-ops")
            raise AssertionError(f"{name}: expected stale approval after affected case edit")
        except stale_errors:
            pass
    oracle.revise(replace(rec_map["HW-101"], tax_rate_bps=600))
    rec_map["HW-101"] = replace(rec_map["HW-101"], tax_rate_bps=600)

    # Fresh preview & approve of POLICY_V2 (now succeeds even though MKT-204 finished earlier)
    ev1_stats = {}
    for name, sys in systems.items():
        # Run oracle separately only once; capture fresh preview/approve per system
        plan, _ = sys.preview(POLICY_V2)
        sys.approve(POLICY_V2, plan.token, by="finance-ops")
        ev1_stats[name] = {"candidates": plan.candidates, "changes": len(plan.changes)}
    oracle.approve(POLICY_V2)
    for name, sys in systems.items():
        _check_all_pending_and_packets("event1_v2", name, sys, oracle)
        # Verify HW-102-DONE remained completed and historical
        done = sys.get("HW-102-DONE")
        assert done.closed and done.verdict.outcome == "auto_approve"
        # Verify stale worker with pre-cutover version of HW-101 is blocked
        try:
            sys.finish("HW-101", pre_v1_hw101[name])
            raise AssertionError(f"{name}: expected Stale on pre-cutover HW-101")
        except stale_errors:
            pass
        # Verify review-held HW-103-MISSING-COUNTRY cannot finish
        try:
            sys.finish("HW-103-MISSING-COUNTRY", sys.get("HW-103-MISSING-COUNTRY").version)
            raise AssertionError(f"{name}: expected NeedsReview on HW-103-MISSING-COUNTRY")
        except review_errors:
            pass
    step_counts_by_phase["event1_new_exception_and_tax_edit"] = {
        name: sys.meter.snapshot() for name, sys in systems.items()
    }
    for sys in systems.values():
        sys.meter.reset()

    # --- EVENT 2: Live revisions (missing fact resolved, quote-only edit, owner transfer) ---
    # 2a. Resolve missing vendor.country on HW-103 -> exits review back to auto_approve
    hw103_fixed = replace(
        rec_map["HW-103-MISSING-COUNTRY"],
        vendor=replace(rec_map["HW-103-MISSING-COUNTRY"].vendor, country="US"),
    )
    # 2b. Quote-only revision on HW-108 (tax rate change; compliance must be reused!)
    hw108_tax = replace(rec_map["HW-108-US-COMPUTE"], tax_rate_bps=725)
    # 2c. Owner transfer on HW-105 (quote & compliance must be reused; only packet reruns!)
    for name, sys in systems.items():
        sys.revise(hw103_fixed, sys.get("HW-103-MISSING-COUNTRY").version)
        sys.revise(hw108_tax, sys.get("HW-108-US-COMPUTE").version)
        sys.transfer("HW-105-LAPTOP-NO-COUNTRY", sys.get("HW-105-LAPTOP-NO-COUNTRY").version, "diana")
    oracle.revise(hw103_fixed)
    oracle.revise(hw108_tax)
    oracle.transfer("HW-105-LAPTOP-NO-COUNTRY", "diana")
    rec_map["HW-103-MISSING-COUNTRY"] = hw103_fixed
    rec_map["HW-108-US-COMPUTE"] = hw108_tax
    rec_map["HW-105-LAPTOP-NO-COUNTRY"] = replace(rec_map["HW-105-LAPTOP-NO-COUNTRY"], buyer="diana")
    for name, sys in systems.items():
        _check_all_pending_and_packets("event2_live_edits", name, sys, oracle)
    step_counts_by_phase["event2_revisions_and_transfer"] = {
        name: sys.meter.snapshot() for name, sys in systems.items()
    }
    for sys in systems.values():
        sys.meter.reset()

    # --- EVENT 3: Team 2 exception + corroboration (evidence-only) + conflict + restore ---
    for phase_label, pol in (
        ("event3a_mkt_exception", POLICY_V3),
        ("event3b_corroborate", POLICY_V3_CORROB),
        ("event3c_conflict", POLICY_V3_CONFLICT),
        ("event3d_restore_v3", POLICY_V3),
    ):
        for name, sys in systems.items():
            plan, _ = sys.preview(pol)
            sys.approve(pol, plan.token, by="legal-ops")
        oracle.approve(pol)
        for name, sys in systems.items():
            _check_all_pending_and_packets(phase_label, name, sys, oracle)
    step_counts_by_phase["event3_team2_exception_corrob_conflict"] = {
        name: sys.meter.snapshot() for name, sys in systems.items()
    }
    for sys in systems.values():
        sys.meter.reset()

    # --- EVENT 4: Operational day advance (no policy text edit; hardware freeze expires) ---
    for name, sys in systems.items():
        plan, _ = sys.preview(POLICY_V3, DAY_EXPIRE)
        sys.approve(POLICY_V3, plan.token, DAY_EXPIRE, by="clock-tick")
    oracle.approve(POLICY_V3, DAY_EXPIRE)
    for name, sys in systems.items():
        _check_all_pending_and_packets("event4_day_expire", name, sys, oracle)
    step_counts_by_phase["event4_day_expire"] = {
        name: sys.meter.snapshot() for name, sys in systems.items()
    }
    for sys in systems.values():
        sys.meter.reset()

    # --- MAINTENANCE M1: New policy rules on preexisting fields (vendor.tier, agency.msa_on_file) ---
    # First prove that minimal hand-picked raw_reissue projection MISSES M1!
    min_raw = RawReissueIntegration(minimal_projection=True)
    min_raw.load(curated_records(), POLICY_V1, DAY_0)
    p_m1, _ = min_raw.preview(POLICY_M1, DAY_EXPIRE)
    min_raw.approve(POLICY_M1, p_m1.token, DAY_EXPIRE, by="ops")
    oracle_m1_check = FullReplayOracle()
    oracle_m1_check.load(curated_records(), POLICY_V1, DAY_0)
    oracle_m1_check.approve(POLICY_M1, DAY_EXPIRE)
    m1_minimal_false_reviews = 0
    m1_minimal_degraded_repairs = 0
    for k in sorted(oracle_m1_check.records):
        actual_v = _as_oracle_verdict(min_raw.get(k).verdict)
        exp_v = oracle_m1_check.verdicts[k]
        if actual_v != exp_v:
            if actual_v.outcome == "review" and exp_v.outcome not in ("vendor_risk_review", "legal_hold"):
                m1_minimal_false_reviews += 1
            else:
                m1_minimal_degraded_repairs += 1
    m1_minimal_missed = m1_minimal_false_reviews + m1_minimal_degraded_repairs
    min_raw.close()

    # Now run M1 on all full systems (all should have 0 misses):
    for name, sys in systems.items():
        plan, _ = sys.preview(POLICY_M1, DAY_EXPIRE)
        sys.approve(POLICY_M1, plan.token, DAY_EXPIRE, by="risk-ops")
    oracle.approve(POLICY_M1, DAY_EXPIRE)
    for name, sys in systems.items():
        _check_all_pending_and_packets("M1_preexisting_fields", name, sys, oracle)
    step_counts_by_phase["M1_preexisting_fields"] = {
        name: sys.meter.snapshot() for name, sys in systems.items()
    }
    for sys in systems.values():
        sys.meter.reset()

    # --- MAINTENANCE M2: Wholly new intake field (extra_attrs.ai_subprocessor) ---
    for name, sys in systems.items():
        plan, _ = sys.preview(POLICY_M2, DAY_EXPIRE)
        sys.approve(POLICY_M2, plan.token, DAY_EXPIRE, by="ai-governance")
    oracle.approve(POLICY_M2, DAY_EXPIRE)
    for name, sys in systems.items():
        _check_all_pending_and_packets("M2_wholly_new_field_all_review", name, sys, oracle)
    # Supply ai_subprocessor=no on MKT-201 (exits ai-subprocessor review back to privacy_review)
    mkt201_ai = replace(rec_map["MKT-201"], extra_attrs={"ai_subprocessor": "no"})
    for name, sys in systems.items():
        sys.revise(mkt201_ai, sys.get("MKT-201").version)
    oracle.revise(mkt201_ai)
    rec_map["MKT-201"] = mkt201_ai
    for name, sys in systems.items():
        _check_all_pending_and_packets("M2_field_populated", name, sys, oracle)
    step_counts_by_phase["M2_wholly_new_field"] = {
        name: sys.meter.snapshot() for name, sys in systems.items()
    }
    for sys in systems.values():
        sys.meter.reset()

    # --- MAINTENANCE M3: App step code reads new fields (sanctions_checked, urgent, agency.region) ---
    # First test realistic drift failure when rival manual_deps developer forgets to update _hw_step_keys!
    drifted_rival = IndexedRivalIntegration(mode="manual_deps", sync_deps_on_m3=False)
    drifted_oracle = FullReplayOracle()
    m3_recs = curated_records()
    drifted_rival.load(m3_recs, POLICY_V1, DAY_0)
    drifted_oracle.load(m3_recs, POLICY_V1, DAY_0)
    for r in m3_recs:
        drifted_rival.draft(record_key(r))
    # Upgrade code to v2 without updating manual dep tuples, then mutate urgent + sanctions_checked + region:
    drifted_rival.upgrade_step_code(2)
    drifted_oracle.code_version = 2
    hw108_m3 = replace(
        m3_recs[7],
        urgent=True,
        vendor=replace(m3_recs[7].vendor, sanctions_checked=False),
    )
    mkt201_m3 = replace(
        m3_recs[8],
        agency=replace(m3_recs[8].agency, region="APAC"),
    )
    drifted_rival.revise(hw108_m3, drifted_rival.get("HW-108-US-COMPUTE").version)
    drifted_rival.revise(mkt201_m3, drifted_rival.get("MKT-201").version)
    drifted_oracle.revise(hw108_m3)
    drifted_oracle.revise(mkt201_m3)
    m3_drifted_check = _check_all_pending_and_packets(
        "M3_drifted_rival", "indexed_rival_manual_deps_drifted", drifted_rival, drifted_oracle, allow_mismatches=True
    )
    drifted_rival.close()

    # Even if a team DOES flush caches at deploy time, forgetting to update _hw_step_keys/_mkt_step_keys
    # still causes silent stale packets on subsequent live edits to urgent/sanctions_checked/region!
    drifted_post_deploy = IndexedRivalIntegration(mode="manual_deps", sync_deps_on_m3=False)
    drifted_pd_oracle = FullReplayOracle()
    drifted_post_deploy.load(m3_recs, POLICY_V1, DAY_0)
    drifted_pd_oracle.load(m3_recs, POLICY_V1, DAY_0)
    drifted_post_deploy.upgrade_step_code(2, flush_on_deploy=True)
    drifted_pd_oracle.code_version = 2
    for r in m3_recs:
        drifted_post_deploy.draft(record_key(r))
    drifted_post_deploy.revise(hw108_m3, drifted_post_deploy.get("HW-108-US-COMPUTE").version)
    drifted_post_deploy.revise(mkt201_m3, drifted_post_deploy.get("MKT-201").version)
    drifted_pd_oracle.revise(hw108_m3)
    drifted_pd_oracle.revise(mkt201_m3)
    m3_post_deploy_drifted_check = _check_all_pending_and_packets(
        "M3_post_deploy_drifted_rival",
        "indexed_rival_manual_deps_post_deploy_drifted",
        drifted_post_deploy,
        drifted_pd_oracle,
        allow_mismatches=True,
    )
    drifted_post_deploy.close()

    # Now run M3 cleanly on all main systems and measure step recomputations (especially whether quote/budget stay reused!):
    oracle.code_version = 2
    for sys in systems.values():
        sys.upgrade_step_code(2)
    hw108_urg = replace(
        rec_map["HW-108-US-COMPUTE"],
        urgent=True,
        vendor=replace(rec_map["HW-108-US-COMPUTE"].vendor, sanctions_checked=False),
    )
    mkt201_reg = replace(rec_map["MKT-201"], agency=replace(rec_map["MKT-201"].agency, region="APAC"))
    for name, sys in systems.items():
        sys.revise(hw108_urg, sys.get("HW-108-US-COMPUTE").version)
        sys.revise(mkt201_reg, sys.get("MKT-201").version)
    oracle.revise(hw108_urg)
    oracle.revise(mkt201_reg)
    for name, sys in systems.items():
        _check_all_pending_and_packets("M3_step_evolution", name, sys, oracle)
    step_counts_by_phase["M3_step_evolution_and_edits"] = {
        name: sys.meter.snapshot() for name, sys in systems.items()
    }

    for sys in systems.values():
        sys.close()

    # --- MAINTENANCE M4: Numeric threshold shift ($5,000 -> $7,500) ---
    m4_records = curated_records()
    m4_oracle = FullReplayOracle()
    m4_oracle.load(m4_records, POLICY_V1, DAY_0)
    m4_oracle.approve(POLICY_M4_RANGES)

    # Rival executes M4 directly in 1 policy cutover (0 adapter edits, 0 migrations):
    m4_rival = IndexedRivalIntegration(mode="whole_draft")
    m4_rival.load(m4_records, POLICY_V1, DAY_0)
    plan_r = m4_rival.engine.preview(POLICY_M4_RANGES)
    m4_rival.engine.approve(POLICY_M4_RANGES, plan_r.token, by="finance-ops")
    rival_m4_parity = all(
        _as_oracle_verdict(m4_rival.get(k).verdict) == m4_oracle.verdicts[k]
        for k in m4_oracle.records
    )
    m4_rival.close()

    # Raw Reissue and Bridged Reissue BOTH reject native range rules and require full pending-case migration:
    m4_raw = RawReissueIntegration()
    m4_raw.load(m4_records, POLICY_V1, DAY_0)
    raw_rejected_range = False
    try:
        m4_raw.preview(POLICY_M4_RANGES)
    except ValueError:
        raw_rejected_range = True
    raw_migrated = m4_raw.migrate_hardware_threshold(750_000)
    raw_m4_parity_after_migration = all(
        _as_oracle_verdict(m4_raw.get(k).verdict) == m4_oracle.verdicts[k]
        for k in m4_oracle.records
    )
    m4_raw.close()

    m4_bridge = BridgedReissueIntegration()
    m4_bridge.load(m4_records, POLICY_V1, DAY_0)
    bridge_rejected_range = False
    try:
        m4_bridge.preview(POLICY_M4_RANGES)
    except ValueError:
        bridge_rejected_range = True
    bridge_migrated = m4_bridge.migrate_hardware_threshold(750_000)
    bridge_m4_parity_after_migration = all(
        _as_oracle_verdict(m4_bridge.get(k).verdict) == m4_oracle.verdicts[k]
        for k in m4_oracle.records
    )
    m4_bridge.close()

    totals_steps = {
        name: sum(sum(phase[name].values()) for phase in step_counts_by_phase.values())
        for name in systems
    }

    return {
        "all_main_systems_oracle_parity": True,
        "event1_candidates_and_changes": ev1_stats,
        "step_executions_by_phase": step_counts_by_phase,
        "total_post_setup_step_executions": totals_steps,
        "m1_minimal_projection_divergences": {
            "total": m1_minimal_missed,
            "false_reviews_on_known_nonmatching": m1_minimal_false_reviews,
            "degraded_direct_repairs": m1_minimal_degraded_repairs,
        },
        "m3_drifted_manual_deps_missed_packets": m3_drifted_check["missed_packets"],
        "m3_post_deploy_drifted_manual_deps_missed_packets": m3_post_deploy_drifted_check["missed_packets"],
        "m4_numeric_threshold_shift": {
            "rival_direct_policy_edit_parity": rival_m4_parity,
            "rival_cases_migrated": 0,
            "rival_affected_changes": len(plan_r.changes),
            "raw_reissue_rejected_range_predicate": raw_rejected_range,
            "raw_reissue_cases_migrated_workaround": raw_migrated,
            "raw_reissue_parity_after_migration": raw_m4_parity_after_migration,
            "bridge_rejected_range_predicate": bridge_rejected_range,
            "bridge_cases_migrated_workaround": bridge_migrated,
            "bridge_parity_after_migration": bridge_m4_parity_after_migration,
        },
    }


# ---------------------------------------------------------------------------
# Scaled Benchmark (Index size, timings, candidate selectivity, step reuse)
# ---------------------------------------------------------------------------


def _sqlite_stats(conn: sqlite3.Connection) -> dict[str, int]:
    postings = conn.execute("SELECT count(*) FROM postings").fetchone()[0]
    shapes = conn.execute("SELECT count(*) FROM fields").fetchone()[0]
    page_count = conn.execute("PRAGMA page_count").fetchone()[0]
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    return {
        "postings_rows": postings,
        "distinct_shapes": shapes,
        "db_bytes": page_count * page_size,
    }


def run_scaled_benchmark(count: int = 2_000, rounds: int = 3) -> dict:
    records = scaled_records(count)
    oracle = FullReplayOracle()
    oracle.load(records, POLICY_V1, DAY_0)
    exp_v2 = oracle.approve(POLICY_V2)
    exp_v3 = oracle.approve(POLICY_V3)
    exp_m1 = oracle.approve(POLICY_M1)
    exp_expire = oracle.approve(POLICY_M1, DAY_EXPIRE)

    factories = {
        "raw_reissue": lambda: RawReissueIntegration(),
        "indexed_rival_whole_draft": lambda: IndexedRivalIntegration(mode="whole_draft"),
        "indexed_rival_manual_deps": lambda: IndexedRivalIntegration(mode="manual_deps"),
        "reissue_bridge": lambda: BridgedReissueIntegration(),
    }

    timings: dict[str, dict[str, list[float]]] = {
        name: {"load_draft_ms": [], "cutovers_ms": [], "redraft_ms": []} for name in factories
    }
    step_totals: dict[str, dict[str, int]] = {}
    storage_stats: dict[str, dict[str, int]] = {}
    candidate_totals: dict[str, int] = {}

    for _ in range(rounds):
        for name, make in factories.items():
            sys = make()
            t0 = perf_counter_ns()
            sys.load(records, POLICY_V1, DAY_0)
            for r in records:
                sys.draft(record_key(r))
            t1 = perf_counter_ns()
            timings[name]["load_draft_ms"].append((t1 - t0) / 1e6)

            conn = sys.db._db if hasattr(sys, "db") else (
                sys.compiler.db._db if hasattr(sys, "compiler") else sys.engine._db
            )
            storage_stats[name] = _sqlite_stats(conn)

            sys.meter.reset()
            cut_ns = 0
            redraft_ns = 0
            cands = 0
            for pol, day_arg, expected in (
                (POLICY_V2, None, exp_v2),
                (POLICY_V3, None, exp_v3),
                (POLICY_M1, None, exp_m1),
                (POLICY_M1, DAY_EXPIRE, exp_expire),
            ):
                c0 = perf_counter_ns()
                plan, _ = sys.preview(pol, day_arg)
                sys.approve(pol, plan.token, day_arg, by="ops")
                c1 = perf_counter_ns()
                cut_ns += c1 - c0
                cands += plan.candidates * 2
                if len(plan.changes) != len(expected):
                    raise AssertionError(f"scaled {name}: expected {len(expected)} changes, got {len(plan.changes)}")

                d0 = perf_counter_ns()
                for ch in plan.changes:
                    sys.draft(ch.key)
                d1 = perf_counter_ns()
                redraft_ns += d1 - d0

            timings[name]["cutovers_ms"].append(cut_ns / 1e6)
            timings[name]["redraft_ms"].append(redraft_ns / 1e6)
            step_totals[name] = sys.meter.snapshot()
            candidate_totals[name] = cands
            sys.close()

    return {
        "cases": count,
        "rounds": rounds,
        "changes_across_4_sparse_cutovers": len(exp_v2) + len(exp_v3) + len(exp_m1) + len(exp_expire),
        "median_wall_ms": {
            name: {k: round(median(v), 2) for k, v in m.items()} for name, m in timings.items()
        },
        "storage_after_load": storage_stats,
        "policy_candidate_evaluations_4_cutovers": candidate_totals,
        "post_setup_step_executions": step_totals,
        "post_setup_total_steps": {name: sum(c.values()) for name, c in step_totals.items()},
    }


# ---------------------------------------------------------------------------
# Falsifiable Losing-Condition Evaluator
# ---------------------------------------------------------------------------


def evaluate_losing_conditions(static_m: dict, func_m: dict, scaled_m: dict) -> dict:
    loc = static_m["outside_team_integration_loc"]
    deps = static_m["manual_dependencies"]

    bridge_t2_loc = loc["reissue_bridge"]["team2_marketing"]
    rival_wd_t2_loc = loc["indexed_rival_whole_draft"]["team2_marketing"]
    rival_md_t2_loc = loc["indexed_rival_manual_deps"]["team2_marketing"]
    raw_t2_loc = loc["raw_reissue"]["team2_marketing"]

    bridge_total = loc["reissue_bridge"]["total_team_code"]
    rival_wd_total = loc["indexed_rival_whole_draft"]["total_including_engine"]
    rival_md_total = loc["indexed_rival_manual_deps"]["total_including_engine"]
    rival_wd_adapters = loc["indexed_rival_whole_draft"]["adapters_only_if_engine_existed"]
    rival_md_adapters = loc["indexed_rival_manual_deps"]["adapters_only_if_engine_existed"]

    bridge_cut_ms = scaled_m["median_wall_ms"]["reissue_bridge"]["cutovers_ms"]
    rival_cut_ms = scaled_m["median_wall_ms"]["indexed_rival_whole_draft"]["cutovers_ms"]

    bridge_steps = scaled_m["post_setup_total_steps"]["reissue_bridge"]
    rival_wd_steps = scaled_m["post_setup_total_steps"]["indexed_rival_whole_draft"]
    rival_md_steps = scaled_m["post_setup_total_steps"]["indexed_rival_manual_deps"]

    gates = {
        "G1_zero_missed_decisions_and_packets_M1_M3": {
            "passed": bool(func_m["all_main_systems_oracle_parity"]),
            "detail": "All main systems matched FullReplayOracle across Events 1-4 and M1-M3.",
        },
        "G2_team2_adaptation_smaller_than_rival_and_raw": {
            "passed": bridge_t2_loc < rival_wd_t2_loc and bridge_t2_loc < rival_md_t2_loc and bridge_t2_loc < raw_t2_loc,
            "bridge_team2_loc": bridge_t2_loc,
            "rival_whole_draft_team2_loc": rival_wd_t2_loc,
            "rival_manual_deps_team2_loc": rival_md_t2_loc,
            "raw_reissue_team2_loc": raw_t2_loc,
        },
        "G3_total_outside_code_smaller_than_building_rival": {
            "passed": (
                bridge_total < rival_wd_total
                and bridge_total < rival_md_total
                and bridge_total < rival_wd_adapters
                and bridge_total < rival_md_adapters
            ),
            "bridge_team_loc": bridge_total,
            "rival_whole_draft_adapters_only_loc": rival_wd_adapters,
            "rival_manual_deps_adapters_only_loc": rival_md_adapters,
            "rival_whole_draft_total_with_engine_loc": rival_wd_total,
            "rival_manual_deps_total_with_engine_loc": rival_md_total,
        },
        "G4_fewer_manual_dependencies_than_both_rivals_and_raw": {
            "passed": (
                deps["reissue_bridge"]["total_manual_dependency_sites"]
                < deps["indexed_rival_whole_draft"]["total_manual_dependency_sites"]
                and deps["reissue_bridge"]["total_manual_dependency_sites"]
                < deps["indexed_rival_manual_deps"]["total_manual_dependency_sites"]
                and deps["reissue_bridge"]["total_manual_dependency_sites"]
                < deps["raw_reissue"]["total_manual_dependency_sites"]
            ),
            "counts": {k: v["total_manual_dependency_sites"] for k, v in deps.items()},
        },
        "G5_no_excessive_step_invalidations_vs_optimal_manual_deps": {
            "passed": bridge_steps <= rival_md_steps and bridge_steps < rival_wd_steps,
            "bridge_steps": bridge_steps,
            "rival_manual_deps_steps": rival_md_steps,
            "rival_whole_draft_steps": rival_wd_steps,
        },
        "G6_cutover_overhead_within_5x_of_rival": {
            "passed": bridge_cut_ms <= 5.0 * max(rival_cut_ms, 0.01),
            "bridge_cutovers_ms": bridge_cut_ms,
            "rival_cutovers_ms": rival_cut_ms,
            "ratio": round(bridge_cut_ms / max(rival_cut_ms, 0.01), 2),
        },
        "G7_honest_losing_boundary_M4_numeric_ranges": {
            "reissue_loses_M4": bool(func_m["m4_numeric_threshold_shift"]["bridge_rejected_range_predicate"]),
            "rival_wins_M4": bool(func_m["m4_numeric_threshold_shift"]["rival_direct_policy_edit_parity"]),
            "detail": (
                "Reissue (raw and bridged) loses M4: shifting a numeric threshold ($5k -> $7.5k) "
                "requires editing the band extractor and migrating every pending hardware case, "
                "whereas the indexed rival updates one rule with zero migrations."
            ),
        },
    }
    return gates


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=int, default=2_000)
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()

    static_m = measure_static_effort()
    func_m = run_functional_scenario()
    scaled_m = run_scaled_benchmark(count=args.cases, rounds=args.rounds)
    gates = evaluate_losing_conditions(static_m, func_m, scaled_m)

    report = {
        "static_effort": static_m,
        "functional_scenario": func_m,
        "scaled_benchmark": scaled_m,
        "losing_condition_gates": gates,
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
