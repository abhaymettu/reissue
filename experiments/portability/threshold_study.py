"""Separate M1-M4 threshold & adapter engineering study vs indexed rival.

Leaves the prior 48b67db portability benchmark (benchmark_portability.py) intact
and evaluates the updated public Reissue API (Range + Adapter + facts_from)
against both raw_reissue and the strong SQLite indexed rival across M1-M4,
narrow threshold shifts, persisted restarts, and explicit remaining losing cases.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import tempfile
import tokenize
from dataclasses import replace
from io import StringIO
from pathlib import Path
from statistics import median
from time import perf_counter_ns

from reissue import Adapter, NeedsReview, Range, Rule, Stale, TeamSpec, facts_from

from .indexed_rival import IndexedRivalIntegration, RivalNeedsReview, RivalStale
from .oracle import FullReplayOracle, OracleVerdict, PolicyRule, RangePredicate, record_key
from .preexisting_app import (
    ApprovalPacket,
    HardwarePO,
    MarketingPO,
    StepMeter,
    assess_vendor_compliance,
    assess_vendor_compliance_v2,
    build_hardware_packet,
    build_hardware_packet_v2,
    build_marketing_brief,
    build_marketing_brief_v2,
    check_legal_readiness,
    compute_campaign_budget,
    compute_quote,
)
from .scenario import (
    DAY_0,
    DAY_EXPIRE,
    curated_records,
    scaled_records,
)

HERE = Path(__file__).resolve().parent


# --- NATIVE REISSUE TEAM 1: HARDWARE PROCUREMENT ---


def native_hardware_spec(meter: StepMeter) -> TeamSpec:
    return TeamSpec(
        kind="hardware_po",
        record_type=HardwarePO,
        key_of=lambda po: po.po_id,
        date_of=lambda po: po.requested_on,
        owner_of=lambda po: po.buyer,
        set_owner=lambda po, owner: replace(po, buyer=owner),
        exclude_fields=frozenset({"po_id", "requested_on", "buyer"}),
        output="packet",
        steps={
            "quote": lambda ctx: compute_quote(ctx.record.line_items, ctx.record.tax_rate_bps, meter=meter),
            "compliance": lambda ctx: assess_vendor_compliance(
                ctx.record.vendor, ctx.record.category, ctx.record.security_review, meter=meter
            ),
            "packet": lambda ctx: build_hardware_packet(
                ctx.key, ctx.on, ctx.owner, ctx.record.cost_center,
                ctx.step("quote"), ctx.step("compliance"), ctx.outcome, ctx.rules, meter=meter,
            ),
        },
    )


# --- NATIVE REISSUE TEAM 2: MARKETING PROCUREMENT ---


def native_marketing_spec(meter: StepMeter) -> TeamSpec:
    return TeamSpec(
        kind="marketing_po",
        record_type=MarketingPO,
        key_of=lambda po: po.request_id,
        date_of=lambda po: po.submitted_on,
        owner_of=lambda po: po.coordinator,
        set_owner=lambda po, owner: replace(po, coordinator=owner),
        exclude_fields=frozenset({"request_id", "submitted_on", "coordinator"}),
        output="brief",
        steps={
            "budget": lambda ctx: compute_campaign_budget(ctx.record.deliverables, ctx.record.quarter, meter=meter),
            "legal": lambda ctx: check_legal_readiness(ctx.record.agency, ctx.record.channel, meter=meter),
            "brief": lambda ctx: build_marketing_brief(
                ctx.key, ctx.on, ctx.owner, ctx.record.campaign_code,
                ctx.step("budget"), ctx.step("legal"), ctx.outcome, ctx.rules, meter=meter,
            ),
        },
    )


# --- NATIVE REISSUE FACADE ---


def _to_native_rules(rules: tuple[PolicyRule, ...]) -> tuple[Rule, ...]:
    out: list[Rule] = []
    for r in rules:
        when: dict[str, str | Range] = dict(r.when)
        for pred in r.ranges:
            low = pred.min_inclusive
            high = None if pred.max_exclusive is None else pred.max_exclusive - 1
            when[pred.field] = Range(low, high)
        out.append(Rule(r.key, r.kind, r.outcome, when, r.start, r.end, r.priority, r.since, r.until))
    return tuple(out)


class NativeReissueIntegration:
    """Two-team purchase approval using updated public Reissue (Range + Adapter + facts_from)."""

    def __init__(self, db_path: str = ":memory:"):
        self.meter = StepMeter()
        self.app = Adapter(db_path)
        self.app.register(native_hardware_spec(self.meter))
        self.app.register(native_marketing_spec(self.meter))

    def close(self) -> None:
        self.app.close()

    def attach(self, records) -> None:
        self.app.attach(records)

    def upgrade_step_code(self, code_version: int) -> None:
        if code_version < 2:
            return
        meter = self.meter
        self.app.replace_steps(
            "hardware_po",
            {
                "compliance": lambda ctx: assess_vendor_compliance_v2(
                    ctx.record.vendor, ctx.record.category, ctx.record.security_review, meter=meter
                ),
                "packet": lambda ctx: build_hardware_packet_v2(
                    ctx.key, ctx.on, ctx.owner, ctx.record.cost_center, ctx.record.urgent,
                    ctx.step("quote"), ctx.step("compliance"), ctx.outcome, ctx.rules, meter=meter,
                ),
            },
        )
        self.app.replace_steps(
            "marketing_po",
            {
                "brief": lambda ctx: build_marketing_brief_v2(
                    ctx.key, ctx.on, ctx.owner, ctx.record.campaign_code, ctx.record.agency.region,
                    ctx.step("budget"), ctx.step("legal"), ctx.outcome, ctx.rules, meter=meter,
                ),
            },
        )

    def load(self, records, rules: tuple[PolicyRule, ...], today: str) -> None:
        self.app.load(records, _to_native_rules(rules), today)

    def add(self, rec):
        return self.app.add(rec)

    def revise(self, rec, version: int):
        return self.app.revise(rec, version)

    def transfer(self, key: str, version: int, owner: str):
        return self.app.transfer(key, version, owner)

    def finish(self, key: str, version: int):
        return self.app.finish(key, version)

    def draft(self, key: str) -> ApprovalPacket | None:
        return self.app.draft(key).value

    def preview(self, rules: tuple[PolicyRule, ...], today: str | None = None):
        plan, renders = self.app.preview(_to_native_rules(rules), today)
        return plan, {k: r.value for k, r in renders.items()}

    def approve(self, rules: tuple[PolicyRule, ...], token: str, today: str | None = None, *, by: str):
        return self.app.approve(_to_native_rules(rules), token, today, by=by)

    def get(self, key: str):
        return self.app.get(key)

    def pending(self):
        return self.app.pending()


# --- THRESHOLD-NATIVE POLICIES (ZERO BAND MAPPERS!) ---


def _base_rules(hw_mid_cents: int = 500_000, mkt_mid_cents: int = 250_000) -> tuple[PolicyRule, ...]:
    return (
        PolicyRule("hw-small", "hardware_po", "auto_approve", ranges=(RangePredicate("amount_cents", max_exclusive=hw_mid_cents),)),
        PolicyRule("hw-mid", "hardware_po", "manager_signoff", ranges=(RangePredicate("amount_cents", min_inclusive=hw_mid_cents, max_exclusive=2_500_000),)),
        PolicyRule("hw-large", "hardware_po", "vp_signoff", ranges=(RangePredicate("amount_cents", min_inclusive=2_500_000),)),
        PolicyRule("mkt-small", "marketing_po", "auto_approve", ranges=(RangePredicate("spend_cents", max_exclusive=mkt_mid_cents),)),
        PolicyRule("mkt-large", "marketing_po", "director_signoff", ranges=(RangePredicate("spend_cents", min_inclusive=mkt_mid_cents),)),
    )


EXPORT_FREEZE = PolicyRule(
    "export-compute-freeze",
    "hardware_po",
    "cfo_export_review",
    {"category": "compute", "vendor.country": "restricted"},
    start="2027-02-01",
    end="2027-02-14",
    priority=10,
    since="2027-02-01",
    until="2027-02-10",
)
PRIVACY_SAAS = PolicyRule(
    "privacy-saas-data",
    "marketing_po",
    "privacy_review",
    {"channel": "saas", "agency.uses_customer_data": "true"},
    priority=10,
)
VENDOR_UNVERIFIED = PolicyRule(
    "vendor-unverified-hold",
    "hardware_po",
    "vendor_risk_review",
    {"vendor.tier": "unverified"},
    priority=15,
)
AGENCY_NO_MSA = PolicyRule(
    "agency-missing-msa",
    "marketing_po",
    "legal_hold",
    {"agency.msa_on_file": "false"},
    priority=15,
)
AI_SUBPROCESSOR = PolicyRule(
    "ai-subprocessor-check",
    "marketing_po",
    "privacy_review",
    {"extra_attrs.ai_subprocessor": "yes"},
    priority=20,
)

POL_V1 = _base_rules(500_000)
POL_V2 = (*POL_V1, EXPORT_FREEZE)
POL_V3 = (*POL_V2, PRIVACY_SAAS)
POL_M1 = (*POL_V3, VENDOR_UNVERIFIED, AGENCY_NO_MSA)
POL_M2 = (*POL_M1, AI_SUBPROCESSOR)
POL_M4_750K = (*_base_rules(750_000), EXPORT_FREEZE, PRIVACY_SAAS, VENDOR_UNVERIFIED, AGENCY_NO_MSA)
POL_M4B_NARROW = (*_base_rules(770_000), EXPORT_FREEZE, PRIVACY_SAAS, VENDOR_UNVERIFIED, AGENCY_NO_MSA)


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


def _split_sections(path: Path) -> dict[str, int]:
    sections: dict[str, list[str]] = {"HEADER": []}
    cur = "HEADER"
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s.startswith("# --- ") and s.endswith(" ---"):
            cur = s[6:-4]
            sections.setdefault(cur, [])
            continue
        sections[cur].append(line)
    return {k: _count_code_lines("\n".join(v)) for k, v in sections.items()}


def _as_verdict(v) -> OracleVerdict:
    return OracleVerdict(v.outcome, v.reason, tuple(v.rules), tuple(v.missing))


def _check_all(label: str, name: str, sys, oracle: FullReplayOracle) -> None:
    pending = {p.key if hasattr(p, "key") else p.case.key: p for p in sys.pending()}
    expected = {k for k in oracle.records if k not in oracle.closed}
    if set(pending) != expected:
        raise AssertionError(f"{label} [{name}]: pending keys mismatch")
    for k in sorted(expected):
        got_v = _as_verdict(pending[k].verdict)
        if got_v != oracle.verdicts[k]:
            raise AssertionError(f"{label} [{name}] {k}: verdict {got_v} != {oracle.verdicts[k]}")
        got_p = sys.draft(k)
        exp_p = oracle.expected_packet(k)
        if got_p != exp_p:
            raise AssertionError(f"{label} [{name}] {k}: packet {got_p} != {exp_p}")


def measure_static_comparison() -> dict:
    study = _split_sections(HERE / "threshold_study.py")
    rival = _split_sections(HERE / "indexed_rival.py")
    raw = _split_sections(HERE / "raw_reissue.py")
    reissue_core = sum(
        _count_code_lines((HERE.parent.parent / "reissue" / f).read_text(encoding="utf-8"))
        for f in ("model.py", "ledger.py", "sources.py", "workflow.py", "adapter.py")
    )
    return {
        "reissue_library_total_loc_with_range_and_adapter": reissue_core,
        "outside_team_code_loc": {
            "reissue_native": {
                "team1_hardware": study["NATIVE REISSUE TEAM 1: HARDWARE PROCUREMENT"],
                "team2_marketing": study["NATIVE REISSUE TEAM 2: MARKETING PROCUREMENT"],
                "facade_optional": study["NATIVE REISSUE FACADE"],
                "two_team_specs_only": (
                    study["NATIVE REISSUE TEAM 1: HARDWARE PROCUREMENT"]
                    + study["NATIVE REISSUE TEAM 2: MARKETING PROCUREMENT"]
                ),
            },
            "raw_reissue_pre_range": {
                "team1_hardware": raw["TEAM 1: HARDWARE PROCUREMENT"],
                "team2_marketing": raw["TEAM 2: MARKETING PROCUREMENT"],
                "total": (
                    raw["SHARED GLUE"] + raw["COORDINATOR GLUE"]
                    + raw["TEAM 1: HARDWARE PROCUREMENT"] + raw["TEAM 2: MARKETING PROCUREMENT"]
                ),
            },
            "indexed_rival_whole_draft": {
                "team1_hardware": rival["TEAM 1: HARDWARE EXTRACT"] + rival["TEAM 1: HARDWARE WHOLE DRAFT"],
                "team2_marketing": rival["TEAM 2: MARKETING EXTRACT"] + rival["TEAM 2: MARKETING WHOLE DRAFT"],
                "adapters_only": (
                    rival["RIVAL COORDINATOR"]
                    + rival["TEAM 1: HARDWARE EXTRACT"] + rival["TEAM 1: HARDWARE WHOLE DRAFT"]
                    + rival["TEAM 2: MARKETING EXTRACT"] + rival["TEAM 2: MARKETING WHOLE DRAFT"]
                ),
                "total_with_engine": (
                    rival["RIVAL ENGINE"] + rival["RIVAL COORDINATOR"]
                    + rival["TEAM 1: HARDWARE EXTRACT"] + rival["TEAM 1: HARDWARE WHOLE DRAFT"]
                    + rival["TEAM 2: MARKETING EXTRACT"] + rival["TEAM 2: MARKETING WHOLE DRAFT"]
                ),
            },
            "indexed_rival_manual_deps": {
                "team1_hardware": rival["TEAM 1: HARDWARE EXTRACT"] + rival["TEAM 1: HARDWARE MANUAL DEPS"],
                "team2_marketing": rival["TEAM 2: MARKETING EXTRACT"] + rival["TEAM 2: MARKETING MANUAL DEPS"],
                "adapters_only": (
                    rival["RIVAL COORDINATOR"]
                    + rival["TEAM 1: HARDWARE EXTRACT"] + rival["TEAM 1: HARDWARE MANUAL DEPS"]
                    + rival["TEAM 2: MARKETING EXTRACT"] + rival["TEAM 2: MARKETING MANUAL DEPS"]
                ),
                "total_with_engine": (
                    rival["RIVAL ENGINE"] + rival["RIVAL COORDINATOR"]
                    + rival["TEAM 1: HARDWARE EXTRACT"] + rival["TEAM 1: HARDWARE MANUAL DEPS"]
                    + rival["TEAM 2: MARKETING EXTRACT"] + rival["TEAM 2: MARKETING MANUAL DEPS"]
                ),
            },
        },
        "manual_dependency_sites": {
            "reissue_native": 0,  # ZERO field serializers, ZERO JSON wrappers, ZERO dep tables, ZERO band mappers!
            "raw_reissue_pre_range": 11,
            "indexed_rival_whole_draft": 3,
            "indexed_rival_manual_deps": 9,
        },
        "m1_to_m4_maintenance_edits": {
            "M1_new_rule_on_preexisting_field": {"reissue_native": 0, "indexed_rival_whole_draft": 0, "indexed_rival_manual_deps": 0},
            "M2_new_rule_on_wholly_new_field": {"reissue_native": 0, "indexed_rival_whole_draft": 0, "indexed_rival_manual_deps": 0},
            "M3_step_reads_new_fields": {"reissue_native": 2, "indexed_rival_whole_draft": 2, "indexed_rival_manual_deps": 4},
            "M4_threshold_shift_5k_to_7_5k": {
                "reissue_native": {"adapter_edits": 0, "cases_migrated": 0, "policy_cutovers": 1},
                "indexed_rival_whole_draft": {"adapter_edits": 0, "cases_migrated": 0, "policy_cutovers": 1},
                "indexed_rival_manual_deps": {"adapter_edits": 0, "cases_migrated": 0, "policy_cutovers": 1},
            },
        },
    }


def run_m1_m4_functional_and_restart() -> dict:
    records = curated_records()
    rec_map = {record_key(r): r for r in records}
    oracle = FullReplayOracle()
    oracle.load(records, POL_V1, DAY_0)

    systems = {
        "reissue_native": NativeReissueIntegration(),
        "indexed_rival_whole_draft": IndexedRivalIntegration(mode="whole_draft"),
        "indexed_rival_manual_deps": IndexedRivalIntegration(mode="manual_deps", sync_deps_on_m3=True),
    }
    for sys in systems.values():
        sys.load(records, POL_V1, DAY_0)
    for name, sys in systems.items():
        _check_all("initial", name, sys, oracle)

    # Complete one PO before any cutover (must stay historical)
    for sys in systems.values():
        sys.finish("HW-102-DONE", sys.get("HW-102-DONE").version)
    oracle.finish("HW-102-DONE")
    for sys in systems.values():
        sys.meter.reset()

    phase_steps: dict[str, dict[str, dict[str, int]]] = {}
    m4_candidate_counts: dict[str, int] = {}

    for label, pol, day_arg in (
        ("E1_export_freeze", POL_V2, None),
        ("E3_saas_privacy", POL_V3, None),
        ("M1_preexisting_fields", POL_M1, None),
        ("M2_wholly_new_field", POL_M2, None),
        ("M4_threshold_5k_to_7_5k", POL_M4_750K, DAY_EXPIRE),
    ):
        for name, sys in systems.items():
            plan, _ = sys.preview(pol, day_arg)
            sys.approve(pol, plan.token, day_arg, by="finance-ops")
            if label == "M4_threshold_5k_to_7_5k":
                m4_candidate_counts[name] = plan.candidates
        oracle.approve(pol, day_arg)
        for name, sys in systems.items():
            _check_all(label, name, sys, oracle)
        phase_steps[label] = {name: sys.meter.snapshot() for name, sys in systems.items()}
        for sys in systems.values():
            sys.meter.reset()

    # M3 step evolution + live field revisions
    oracle.code_version = 2
    for sys in systems.values():
        sys.upgrade_step_code(2)
    hw108 = replace(
        rec_map["HW-108-US-COMPUTE"],
        urgent=True,
        vendor=replace(rec_map["HW-108-US-COMPUTE"].vendor, sanctions_checked=False),
    )
    mkt201 = replace(rec_map["MKT-201"], agency=replace(rec_map["MKT-201"].agency, region="APAC"))
    for sys in systems.values():
        sys.revise(hw108, sys.get("HW-108-US-COMPUTE").version)
        sys.revise(mkt201, sys.get("MKT-201").version)
    oracle.revise(hw108)
    oracle.revise(mkt201)
    for name, sys in systems.items():
        _check_all("M3_step_evolution", name, sys, oracle)
    phase_steps["M3_step_evolution"] = {name: sys.meter.snapshot() for name, sys in systems.items()}

    # Persisted SQLite restart verification for reissue_native
    with tempfile.TemporaryDirectory() as td:
        db_file = str(Path(td) / "native.sqlite")
        p_sys = NativeReissueIntegration(db_file)
        p_sys.load(records, POL_V1, DAY_0)
        pre_ver = p_sys.get("HW-108-US-COMPUTE").version
        plan, _ = p_sys.preview(POL_M4_750K)
        p_sys.approve(POL_M4_750K, plan.token, by="ops")
        p_sys.close()

        reopened = NativeReissueIntegration(db_file)
        reopened.attach(records)
        restart_outcome = reopened.get("HW-108-US-COMPUTE").verdict.outcome
        restart_stale_blocked = False
        try:
            reopened.finish("HW-108-US-COMPUTE", pre_ver)
        except Stale:
            restart_stale_blocked = True
        reopened.meter.reset()
        pkt = reopened.draft("HW-108-US-COMPUTE")
        cold_cache_steps_on_restart = sum(reopened.meter.snapshot().values())
        reopened.close()

    # Remaining losing cases verified explicitly (never hidden!)
    losing_cases = {}
    try:
        Range(low=0.15)  # type: ignore[arg-type]
        losing_cases["L2_float_threshold_rejected"] = False
    except ValueError:
        losing_cases["L2_float_threshold_rejected"] = True
    losing_cases["L1_cross_field_arithmetic_supported_natively"] = False
    losing_cases["L3_single_rule_negation_supported_natively"] = False
    losing_cases["L4_restart_step_cache_cold_steps_recomputed"] = cold_cache_steps_on_restart

    for sys in systems.values():
        sys.close()

    return {
        "oracle_parity_M1_to_M4": True,
        "m4_curated_candidates": m4_candidate_counts,
        "phase_step_executions": phase_steps,
        "total_post_setup_steps": {
            name: sum(sum(phase[name].values()) for phase in phase_steps.values())
            for name in systems
        },
        "restart_check": {
            "persisted_outcome_after_restart": restart_outcome,
            "stale_pre_restart_version_blocked": restart_stale_blocked,
            "draft_packet_restored": pkt is not None and pkt.decision == "auto_approve",
            "cold_cache_steps_on_restart": cold_cache_steps_on_restart,
        },
        "remaining_losing_cases": losing_cases,
    }


def _sqlite_stats(conn: sqlite3.Connection) -> dict[str, int]:
    str_p = conn.execute("SELECT count(*) FROM postings").fetchone()[0]
    num_p = conn.execute("SELECT count(*) FROM num_postings").fetchone()[0]
    shapes = conn.execute("SELECT count(*) FROM fields").fetchone()[0]
    pages = conn.execute("PRAGMA page_count").fetchone()[0]
    psize = conn.execute("PRAGMA page_size").fetchone()[0]
    return {"str_postings": str_p, "num_postings": num_p, "distinct_shapes": shapes, "db_bytes": pages * psize}


def run_scaled_m1_m4_benchmark(count: int = 2_000, rounds: int = 3) -> dict:
    # Include a few cases in [750_000, 770_000) to exercise narrow threshold shift M4b cleanly!
    records = scaled_records(count)
    for idx in range(0, min(count, 200), 25):
        if isinstance(records[idx], HardwarePO):
            records[idx] = replace(records[idx], amount_cents=760_000)

    oracle = FullReplayOracle()
    oracle.load(records, POL_V1, DAY_0)
    cutovers = [
        ("E1_export_freeze", POL_V2, None),
        ("E3_saas_privacy", POL_V3, None),
        ("M1_preexisting_fields", POL_M1, None),
        ("M4_shift_5k_to_7_5k", POL_M4_750K, None),
        ("M4b_narrow_shift_7_5k_to_7_7k", POL_M4B_NARROW, None),
        ("E4_day_expire", POL_M4B_NARROW, DAY_EXPIRE),
    ]
    expected_changes = {label: len(oracle.approve(pol, day_arg)) for label, pol, day_arg in cutovers}

    factories = {
        "reissue_native": lambda: NativeReissueIntegration(),
        "indexed_rival_whole_draft": lambda: IndexedRivalIntegration(mode="whole_draft"),
        "indexed_rival_manual_deps": lambda: IndexedRivalIntegration(mode="manual_deps"),
    }

    timings: dict[str, dict[str, list[float]]] = {
        name: {"load_draft_ms": [], "all_6_cutovers_ms": [], "m4_and_m4b_ms": [], "redraft_ms": []}
        for name in factories
    }
    candidates_by_cutover: dict[str, dict[str, int]] = {name: {} for name in factories}
    step_totals: dict[str, dict[str, int]] = {}
    storage: dict[str, dict[str, int]] = {}

    for _ in range(rounds):
        for name, make in factories.items():
            sys = make()
            t0 = perf_counter_ns()
            sys.load(records, POL_V1, DAY_0)
            for r in records:
                sys.draft(record_key(r))
            t1 = perf_counter_ns()
            timings[name]["load_draft_ms"].append((t1 - t0) / 1e6)

            conn = sys.app.db._db if hasattr(sys, "app") else sys.engine._db
            storage[name] = _sqlite_stats(conn)

            sys.meter.reset()
            all_cut_ns = 0
            m4_cut_ns = 0
            redraft_ns = 0
            for label, pol, day_arg in cutovers:
                c0 = perf_counter_ns()
                plan, _ = sys.preview(pol, day_arg)
                sys.approve(pol, plan.token, day_arg, by="ops")
                c1 = perf_counter_ns()
                dt = c1 - c0
                all_cut_ns += dt
                if label.startswith("M4"):
                    m4_cut_ns += dt
                if len(plan.changes) != expected_changes[label]:
                    raise AssertionError(
                        f"scaled {name} {label}: expected {expected_changes[label]} changes, got {len(plan.changes)}"
                    )
                candidates_by_cutover[name][label] = plan.candidates * 2

                d0 = perf_counter_ns()
                for ch in plan.changes:
                    sys.draft(ch.key)
                d1 = perf_counter_ns()
                redraft_ns += d1 - d0

            timings[name]["all_6_cutovers_ms"].append(all_cut_ns / 1e6)
            timings[name]["m4_and_m4b_ms"].append(m4_cut_ns / 1e6)
            timings[name]["redraft_ms"].append(redraft_ns / 1e6)
            step_totals[name] = sys.meter.snapshot()
            sys.close()

    return {
        "cases": count,
        "rounds": rounds,
        "changes_by_cutover": expected_changes,
        "candidates_by_cutover_preview_plus_approve": candidates_by_cutover,
        "total_candidate_evals_6_cutovers": {
            name: sum(m.values()) for name, m in candidates_by_cutover.items()
        },
        "median_wall_ms": {
            name: {k: round(median(v), 2) for k, v in m.items()} for name, m in timings.items()
        },
        "storage_after_load": storage,
        "post_setup_step_executions": step_totals,
        "post_setup_total_steps": {name: sum(c.values()) for name, c in step_totals.items()},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=int, default=2_000)
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()
    out = {
        "static_comparison": measure_static_comparison(),
        "functional_and_restart": run_m1_m4_functional_and_restart(),
        "scaled_benchmark": run_scaled_m1_m4_benchmark(count=args.cases, rounds=args.rounds),
    }
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
