"""Matched-threshold comparison: frozen Reissue 54edbc1 vs equivalent indexed rival.

Gives the ordinary indexed rival the exact same changed-range symmetric-diff
selection, missing/wrong-type ambiguity safety, SQLite durability, review/approval
token binding, and audit history — isolating real adoption, correctness, and
tracing-vs-rework differences from better indexing.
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
from statistics import median, quantiles
from time import perf_counter_ns, process_time_ns

from reissue import Adapter, Case, Ledger, NeedsReview, Range, Rule, Stale, TeamSpec
from reissue.model import INT64_MAX, INT64_MIN

from experiments.portability.preexisting_app import (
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
from experiments.portability.scenario import DAY_0, DAY_EXPIRE, curated_records, scaled_records

from .independent_oracle import IndependentOracle, RefVerdict, SpecRule, eval_facts
from .matched_rival import (
    MatchedIndexedEngine,
    MatchedRivalIntegration,
    MatchedRivalNeedsReview,
    MatchedRivalStale,
    RivalRule,
    deterministic_step_work,
)

HERE = Path(__file__).resolve().parent


# --- REISSUE TEAM 1: HARDWARE PROCUREMENT ---


def reissue_hw_spec(meter: StepMeter, *, work_rounds: int = 0) -> TeamSpec:
    def _quote(ctx):
        deterministic_step_work(f"q:{ctx.key}", work_rounds)
        return compute_quote(ctx.record.line_items, ctx.record.tax_rate_bps, meter=meter)

    def _comp(ctx):
        deterministic_step_work(f"c:{ctx.key}", work_rounds)
        return assess_vendor_compliance(ctx.record.vendor, ctx.record.category, ctx.record.security_review, meter=meter)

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
            "quote": _quote,
            "compliance": _comp,
            "packet": lambda ctx: build_hardware_packet(
                ctx.key, ctx.on, ctx.owner, ctx.record.cost_center,
                ctx.step("quote"), ctx.step("compliance"), ctx.outcome, ctx.rules, meter=meter,
            ),
        },
    )


# --- REISSUE TEAM 2: MARKETING PROCUREMENT ---


def reissue_mkt_spec(meter: StepMeter, *, work_rounds: int = 0) -> TeamSpec:
    def _budget(ctx):
        deterministic_step_work(f"b:{ctx.key}", work_rounds)
        return compute_campaign_budget(ctx.record.deliverables, ctx.record.quarter, meter=meter)

    def _legal(ctx):
        deterministic_step_work(f"l:{ctx.key}", work_rounds)
        return check_legal_readiness(ctx.record.agency, ctx.record.channel, meter=meter)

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
            "budget": _budget,
            "legal": _legal,
            "brief": lambda ctx: build_marketing_brief(
                ctx.key, ctx.on, ctx.owner, ctx.record.campaign_code,
                ctx.step("budget"), ctx.step("legal"), ctx.outcome, ctx.rules, meter=meter,
            ),
        },
    )


# --- REISSUE FACADE ---


def _to_reissue_rules(specs: tuple[SpecRule, ...]) -> tuple[Rule, ...]:
    return tuple(
        Rule(r.key, r.kind, r.outcome, dict(r.when), r.start, r.end, r.priority, r.since, r.until)
        for r in specs
    )


def _to_rival_rules(specs: tuple[SpecRule, ...]) -> tuple[RivalRule, ...]:
    return tuple(
        RivalRule(r.key, r.kind, r.outcome, dict(r.when), r.start, r.end, r.priority, r.since, r.until)
        for r in specs
    )


class ReissuePublicRunner:
    """Two-team runner using ONLY frozen 54edbc1 public interfaces."""

    def __init__(self, db_path: str = ":memory:", *, work_rounds: int = 0):
        self.meter = StepMeter()
        self.work_rounds = work_rounds
        self.app = Adapter(db_path)
        self.app.register(reissue_hw_spec(self.meter, work_rounds=work_rounds))
        self.app.register(reissue_mkt_spec(self.meter, work_rounds=work_rounds))

    def close(self) -> None:
        self.app.close()

    def attach(self, records) -> None:
        self.app.attach(records)

    def upgrade_step_code(self, code_version: int) -> None:
        if code_version < 2:
            return
        meter, wr = self.meter, self.work_rounds

        def _comp_v2(ctx):
            deterministic_step_work(f"c:{ctx.key}", wr)
            return assess_vendor_compliance_v2(
                ctx.record.vendor, ctx.record.category, ctx.record.security_review, meter=meter
            )

        self.app.replace_steps(
            "hardware_po",
            {
                "compliance": _comp_v2,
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

    def load(self, records, specs: tuple[SpecRule, ...], today: str) -> None:
        self.app.load(records, _to_reissue_rules(specs), today)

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

    def preview(self, specs: tuple[SpecRule, ...], today: str | None = None):
        plan, renders = self.app.preview(_to_reissue_rules(specs), today)
        return plan, {k: r.value for k, r in renders.items()}

    def approve(self, specs: tuple[SpecRule, ...], token: str, today: str | None = None, *, by: str):
        return self.app.approve(_to_reissue_rules(specs), token, today, by=by)

    def get(self, key: str):
        return self.app.get(key)

    def pending(self):
        return self.app.pending()

    def rules(self, revision: int | None = None):
        return self.app.rules(revision)

    def history(self, key: str):
        return self.app.history(key)


# ---------------------------------------------------------------------------
# Neutral Policies (E1, E3, M1, M2, M4, M4b narrow, M4c broad, E4 expire)
# ---------------------------------------------------------------------------


def _base_specs(hw_mid_cents: int = 500_000, hw_large_cents: int = 2_500_000) -> tuple[SpecRule, ...]:
    return (
        SpecRule("hw-small", "hardware_po", "auto_approve", {"amount_cents": Range.below(hw_mid_cents)}),
        SpecRule("hw-mid", "hardware_po", "manager_signoff", {"amount_cents": Range(hw_mid_cents, hw_large_cents - 1)}),
        SpecRule("hw-large", "hardware_po", "vp_signoff", {"amount_cents": Range(low=hw_large_cents)}),
        SpecRule("mkt-small", "marketing_po", "auto_approve", {"spend_cents": Range.below(250_000)}),
        SpecRule("mkt-large", "marketing_po", "director_signoff", {"spend_cents": Range(low=250_000)}),
    )


EXPORT_FREEZE = SpecRule(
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
PRIVACY_SAAS = SpecRule(
    "privacy-saas-data",
    "marketing_po",
    "privacy_review",
    {"channel": "saas", "agency.uses_customer_data": "true"},
    priority=10,
)
VENDOR_UNVERIFIED = SpecRule(
    "vendor-unverified-hold",
    "hardware_po",
    "vendor_risk_review",
    {"vendor.tier": "unverified"},
    priority=15,
)
AGENCY_NO_MSA = SpecRule(
    "agency-missing-msa",
    "marketing_po",
    "legal_hold",
    {"agency.msa_on_file": "false"},
    priority=15,
)
AI_SUBPROCESSOR = SpecRule(
    "ai-subprocessor-check",
    "marketing_po",
    "privacy_review",
    {"extra_attrs.ai_subprocessor": "yes"},
    priority=20,
)

POL_V1 = _base_specs(500_000)
POL_V2 = (*POL_V1, EXPORT_FREEZE)
POL_V3 = (*POL_V2, PRIVACY_SAAS)
POL_M1 = (*POL_V3, VENDOR_UNVERIFIED, AGENCY_NO_MSA)
POL_M2 = (*POL_M1, AI_SUBPROCESSOR)
POL_M4 = (*_base_specs(750_000), EXPORT_FREEZE, PRIVACY_SAAS, VENDOR_UNVERIFIED, AGENCY_NO_MSA)
POL_M4B = (*_base_specs(770_000), EXPORT_FREEZE, PRIVACY_SAAS, VENDOR_UNVERIFIED, AGENCY_NO_MSA)
# Broad cutover touching nearly every pending PO across both teams:
# lowers hardware auto-approve to $500 and VP threshold to $10k, and lowers
# marketing auto-approve to $500 (plus changes large marketing to legal_hold).
POL_M4C_BROAD = (
    SpecRule("hw-small", "hardware_po", "auto_approve", {"amount_cents": Range.below(50_000)}),
    SpecRule("hw-mid", "hardware_po", "manager_signoff", {"amount_cents": Range(50_000, 999_999)}),
    SpecRule("hw-large", "hardware_po", "vp_signoff", {"amount_cents": Range(low=1_000_000)}),
    SpecRule("mkt-small", "marketing_po", "auto_approve", {"spend_cents": Range.below(50_000)}),
    SpecRule("mkt-large", "marketing_po", "legal_hold", {"spend_cents": Range(low=50_000)}),
    EXPORT_FREEZE,
    PRIVACY_SAAS,
    VENDOR_UNVERIFIED,
    AGENCY_NO_MSA,
)


def _as_ref(v) -> RefVerdict:
    return RefVerdict(v.outcome, v.reason, tuple(v.rules), tuple(v.missing))


# ---------------------------------------------------------------------------
# 1. Awkward Boundaries & Equal-Indexing Parity Verification
# ---------------------------------------------------------------------------


def run_awkward_boundaries_check() -> dict:
    """Verify exact parity (verdicts, candidates, versions, histories) on awkward boundaries."""
    cases = [
        Case("min64", "po", DAY_0, {"amount_cents": INT64_MIN, "vendor": "US"}),
        Case("min64+1", "po", DAY_0, {"amount_cents": INT64_MIN + 1, "vendor": "US"}),
        Case("neg1", "po", DAY_0, {"amount_cents": -1, "vendor": "US"}),
        Case("zero", "po", DAY_0, {"amount_cents": 0, "vendor": "US"}),
        Case("b499999", "po", DAY_0, {"amount_cents": 499_999, "vendor": "US"}),
        Case("b500000", "po", DAY_0, {"amount_cents": 500_000, "vendor": "US"}),
        Case("b500001", "po", DAY_0, {"amount_cents": 500_001, "vendor": "US"}),
        Case("b749999", "po", DAY_0, {"amount_cents": 749_999, "vendor": "US"}),
        Case("b750000", "po", DAY_0, {"amount_cents": 750_000, "vendor": "US"}),
        Case("max64-1", "po", DAY_0, {"amount_cents": INT64_MAX - 1, "vendor": "US"}),
        Case("max64", "po", DAY_0, {"amount_cents": INT64_MAX, "vendor": "US"}),
        Case("missing-amt", "po", DAY_0, {"vendor": "US"}),
        Case("str-tbd", "po", DAY_0, {"amount_cents": "TBD", "vendor": "US"}),
        Case("str-digits", "po", DAY_0, {"amount_cents": "900000", "vendor": "US"}),
        Case("int-vendor", "po", DAY_0, {"amount_cents": 100_000, "vendor": 42}),
        Case("shadowed", "po", DAY_0, {"vendor": "BLOCKED"}),
        Case("done-early", "po", DAY_0, {"amount_cents": 600_000, "vendor": "US"}),
    ]
    init_rules = (
        SpecRule("small", "po", "auto", {"amount_cents": Range.below(500_000)}),
        SpecRule("mid", "po", "mgr", {"amount_cents": Range(low=500_000)}),
        SpecRule("blocked", "po", "reject", {"vendor": "BLOCKED"}, priority=20),
    )
    transitions = [
        ("shift_5k_to_7_5k", (
            SpecRule("small", "po", "auto", {"amount_cents": Range.below(750_000)}),
            SpecRule("mid", "po", "mgr", {"amount_cents": Range(low=750_000)}),
            SpecRule("blocked", "po", "reject", {"vendor": "BLOCKED"}, priority=20),
        )),
        ("single_sided_to_int64_min", (
            SpecRule("small", "po", "auto", {"amount_cents": Range(INT64_MIN, 749_999)}),
            SpecRule("mid", "po", "mgr", {"amount_cents": Range(750_000, INT64_MAX)}),
            SpecRule("blocked", "po", "reject", {"vendor": "BLOCKED"}, priority=20),
        )),
        ("shrink_extremes_by_one", (
            SpecRule("small", "po", "auto", {"amount_cents": Range(INT64_MIN + 1, 749_999)}),
            SpecRule("mid", "po", "mgr", {"amount_cents": Range(750_000, INT64_MAX - 1)}),
            SpecRule("exact-zero", "po", "zero_audit", {"amount_cents": Range(0, 0)}, priority=5),
            SpecRule("blocked", "po", "reject", {"vendor": "BLOCKED"}, priority=20),
        )),
        ("adjacent_non_overlapping_jump", (
            SpecRule("band", "po", "special", {"amount_cents": Range(0, 100)}, priority=5),
            SpecRule("fallback", "po", "auto", {}),
        )),
        ("adjacent_step_2", (
            SpecRule("band", "po", "special", {"amount_cents": Range(101, 200)}, priority=5),
            SpecRule("fallback", "po", "auto", {}),
        )),
        ("disjoint_jump", (
            SpecRule("band", "po", "special", {"amount_cents": Range(500_000, 750_000)}, priority=5),
            SpecRule("fallback", "po", "auto", {}),
        )),
        ("broad_nearly_everyone", (
            SpecRule("fallback", "po", "vp_review", {"amount_cents": Range(INT64_MIN, INT64_MAX)}),
        )),
    ]

    with tempfile.TemporaryDirectory() as td:
        r_db = Ledger(str(Path(td) / "reissue.sqlite"))
        m_db = MatchedIndexedEngine(str(Path(td) / "rival.sqlite"))
        r_db.load(cases, _to_reissue_rules(init_rules), DAY_0)
        m_db.load([(c.key, c.kind, c.on, dict(c.facts), c.owner) for c in cases], _to_rival_rules(init_rules), DAY_0)

        # Historical completed obligation before any cutover
        r_db.finish("done-early", 1)
        m_db.finish("done-early", 1)

        candidate_parity = {}
        for label, pol in transitions:
            rp = r_db.preview(_to_reissue_rules(pol))
            mp = m_db.preview(_to_rival_rules(pol))
            if rp.candidates != mp.candidates:
                raise AssertionError(f"{label}: candidate mismatch reissue={rp.candidates} rival={mp.candidates}")
            r_changes = [(c.key, c.effect, _as_ref(c.before), _as_ref(c.after)) for c in rp.changes]
            m_changes = [(c.key, c.effect, _as_ref(c.before), _as_ref(c.after)) for c in mp.changes]
            if r_changes != m_changes:
                raise AssertionError(f"{label}: change mismatch")
            r_db.approve(_to_reissue_rules(pol), rp.token, by="ops")
            m_db.approve(_to_rival_rules(pol), mp.token, by="ops")
            candidate_parity[label] = {"candidates": rp.candidates, "changes": len(rp.changes)}

            for c in cases:
                if c.key == "done-early":
                    assert r_db.get(c.key).closed and m_db.get(c.key).closed
                    assert r_db.get(c.key).verdict.outcome == m_db.get(c.key).verdict.outcome == "mgr"
                    continue
                exp = eval_facts(c.kind, c.on, c.facts, pol, DAY_0)
                rv = _as_ref(r_db.get(c.key).verdict)
                mv = _as_ref(m_db.get(c.key).verdict)
                if rv != exp or mv != exp:
                    raise AssertionError(f"{label} {c.key}: exp={exp} reissue={rv} rival={mv}")

        # Verify persisted histories agree identically after close & reopen
        r_db.close()
        m_db.close()
        r_re = Ledger(str(Path(td) / "reissue.sqlite"))
        m_re = MatchedIndexedEngine(str(Path(td) / "rival.sqlite"))
        for c in cases:
            if r_re.history(c.key) != m_re.history(c.key):
                raise AssertionError(f"history mismatch after restart on {c.key}")
        r_re.close()
        m_re.close()

    return {"all_awkward_boundaries_parity": True, "transitions": candidate_parity}


# ---------------------------------------------------------------------------
# 2. Functional M1-M4 + Broad + Mistakes + Disk Restart
# ---------------------------------------------------------------------------


def run_functional_and_mistakes() -> dict:
    records = curated_records()
    rec_map = {r.po_id if isinstance(r, HardwarePO) else r.request_id: r for r in records}
    oracle = IndependentOracle()
    oracle.load(records, POL_V1, DAY_0)

    with tempfile.TemporaryDirectory() as td:
        paths = {
            "reissue_native": str(Path(td) / "reissue.sqlite"),
            "rival_matched_whole_draft": str(Path(td) / "rival_wd.sqlite"),
            "rival_matched_manual_deps": str(Path(td) / "rival_md.sqlite"),
        }
        systems = {
            "reissue_native": ReissuePublicRunner(paths["reissue_native"]),
            "rival_matched_whole_draft": MatchedRivalIntegration(paths["rival_matched_whole_draft"], mode="whole_draft"),
            "rival_matched_manual_deps": MatchedRivalIntegration(paths["rival_matched_manual_deps"], mode="manual_deps", sync_deps_on_m3=True),
        }
        for name, sys in systems.items():
            rules_arg = POL_V1 if name == "reissue_native" else _to_rival_rules(POL_V1)
            sys.load(records, rules_arg, DAY_0)
            for k in sorted(rec_map):
                assert sys.draft(k) == oracle.expected_packet(k)

        for sys in systems.values():
            sys.finish("HW-102-DONE", 1)
            sys.meter.reset()
        oracle.finish("HW-102-DONE")

        # Test stale approval rejection + unrelated finish during preview on M4
        pre_hw108 = {n: s.get("HW-108-US-COMPUTE").version for n, s in systems.items()}
        for name, sys in systems.items():
            pol_arg = POL_M4 if name == "reissue_native" else _to_rival_rules(POL_M4)
            plan, _ = sys.preview(pol_arg)
            # Unrelated marketing case finishes during hardware threshold preview -> still valid!
            sys.finish("MKT-204-UNRELATED-FINISH", sys.get("MKT-204-UNRELATED-FINISH").version)
            # Editing affected hardware case invalidates preview token!
            edited = replace(rec_map["HW-108-US-COMPUTE"], tax_rate_bps=650)
            sys.revise(edited, sys.get("HW-108-US-COMPUTE").version)
            try:
                sys.approve(pol_arg, plan.token, by="ops")
                raise AssertionError(f"{name}: expected stale approval")
            except (Stale, MatchedRivalStale):
                pass
        oracle.finish("MKT-204-UNRELATED-FINISH")
        oracle.revise(replace(rec_map["HW-108-US-COMPUTE"], tax_rate_bps=650))
        rec_map["HW-108-US-COMPUTE"] = replace(rec_map["HW-108-US-COMPUTE"], tax_rate_bps=650)

        # Run E1, E3, M1, M2, M4, M4c broad, E4 expire
        for label, pol, day_arg in (
            ("E1", POL_V2, None),
            ("E3", POL_V3, None),
            ("M1", POL_M1, None),
            ("M2", POL_M2, None),
            ("M4", POL_M4, None),
            ("M4c_broad", POL_M4C_BROAD, DAY_EXPIRE),
        ):
            cands = {}
            for name, sys in systems.items():
                pol_arg = pol if name == "reissue_native" else _to_rival_rules(pol)
                plan, _ = sys.preview(pol_arg, day_arg)
                sys.approve(pol_arg, plan.token, day_arg, by="ops")
                cands[name] = plan.candidates
            assert len(set(cands.values())) == 1, f"{label}: candidate parity failed {cands}"
            oracle.approve(pol, day_arg)
            for name, sys in systems.items():
                for k in sorted(oracle.records):
                    if k in oracle.closed:
                        continue
                    assert _as_ref(sys.get(k).verdict) == oracle.verdicts[k]
                    assert sys.draft(k) == oracle.expected_packet(k)

        # Verify stale pre-cutover version rejected for HW-108 on all 3 systems
        for name, sys in systems.items():
            try:
                sys.finish("HW-108-US-COMPUTE", pre_hw108[name])
                raise AssertionError(f"{name}: stale finish accepted")
            except (Stale, MatchedRivalStale):
                pass

        # M3 step evolution
        oracle.code_version = 2
        for sys in systems.values():
            sys.upgrade_step_code(2)
        hw108_v2 = replace(
            rec_map["HW-108-US-COMPUTE"],
            urgent=True,
            vendor=replace(rec_map["HW-108-US-COMPUTE"].vendor, sanctions_checked=False),
        )
        mkt201_v2 = replace(rec_map["MKT-201"], agency=replace(rec_map["MKT-201"].agency, region="APAC"))
        for sys in systems.values():
            sys.revise(hw108_v2, sys.get("HW-108-US-COMPUTE").version)
            sys.revise(mkt201_v2, sys.get("MKT-201").version)
        oracle.revise(hw108_v2)
        oracle.revise(mkt201_v2)
        rec_map["HW-108-US-COMPUTE"] = hw108_v2
        rec_map["MKT-201"] = mkt201_v2
        for name, sys in systems.items():
            for k in sorted(oracle.records):
                if k not in oracle.closed:
                    assert sys.draft(k) == oracle.expected_packet(k)

        step_totals = {name: sum(sys.meter.snapshot().values()) for name, sys in systems.items()}

        # Close and reopen all 3 on-disk SQLite databases to verify equal restart durability
        for sys in systems.values():
            sys.close()
        reopened = {
            "reissue_native": ReissuePublicRunner(paths["reissue_native"]),
            "rival_matched_whole_draft": MatchedRivalIntegration(paths["rival_matched_whole_draft"], mode="whole_draft"),
            "rival_matched_manual_deps": MatchedRivalIntegration(paths["rival_matched_manual_deps"], mode="manual_deps", sync_deps_on_m3=True),
        }
        restart_ok = {}
        current_recs = list(rec_map.values())
        for name, sys in reopened.items():
            sys.upgrade_step_code(2)
            sys.attach(current_recs)
            # Stale pre-restart version must remain blocked
            blocked = False
            try:
                sys.finish("HW-108-US-COMPUTE", pre_hw108[name])
            except (Stale, MatchedRivalStale):
                blocked = True
            pkt = sys.draft("HW-108-US-COMPUTE")
            done = sys.get("HW-102-DONE")
            restart_ok[name] = {
                "stale_blocked_after_restart": blocked,
                "historical_preserved": done.closed and done.verdict.outcome == "auto_approve",
                "packet_matches_oracle": pkt == oracle.expected_packet("HW-108-US-COMPUTE"),
                "cold_restart_steps_for_1_case": sum(sys.meter.snapshot().values()),
            }
            sys.close()

    # Quantify M3 silent drift mistake on matched rival manual_deps (even WITH deploy flush!)
    drifted = MatchedRivalIntegration(mode="manual_deps", sync_deps_on_m3=False)
    d_oracle = IndependentOracle()
    m3_recs = curated_records()
    drifted.load(m3_recs, _to_rival_rules(POL_V1), DAY_0)
    d_oracle.load(m3_recs, POL_V1, DAY_0)
    drifted.upgrade_step_code(2, flush_on_deploy=True)
    d_oracle.code_version = 2
    for r in m3_recs:
        k = r.po_id if isinstance(r, HardwarePO) else r.request_id
        drifted.draft(k)
    hw_edit = replace(m3_recs[7], urgent=True, vendor=replace(m3_recs[7].vendor, sanctions_checked=False))
    mkt_edit = replace(m3_recs[8], agency=replace(m3_recs[8].agency, region="APAC"))
    drifted.revise(hw_edit, drifted.get("HW-108-US-COMPUTE").version)
    drifted.revise(mkt_edit, drifted.get("MKT-201").version)
    d_oracle.revise(hw_edit)
    d_oracle.revise(mkt_edit)
    drifted_misses = sum(
        1 for k in d_oracle.records if drifted.draft(k) != d_oracle.expected_packet(k)
    )
    drifted.close()

    return {
        "oracle_parity_all_events_M1_to_M4c": True,
        "curated_total_post_setup_steps": step_totals,
        "disk_restart_verification": restart_ok,
        "rival_manual_deps_post_deploy_m3_silent_stale_packets": drifted_misses,
    }


# ---------------------------------------------------------------------------
# 3. Static Maintenance & Adoption Accounting
# ---------------------------------------------------------------------------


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


def measure_static_maintenance() -> dict:
    # Note: RIVAL ENGINE CORE appears twice in matched_rival.py; _split_sections merges same-named keys!
    text = (HERE / "matched_rival.py").read_text(encoding="utf-8")
    sections: dict[str, list[str]] = {"HEADER": []}
    cur = "HEADER"
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("# --- ") and s.endswith(" ---"):
            cur = s[6:-4]
            sections.setdefault(cur, [])
            continue
        sections[cur].append(line)
    rival = {k: _count_code_lines("\n".join(v)) for k, v in sections.items()}
    study = _split_sections(HERE / "study.py")

    t1_wd = rival["TEAM 1: HARDWARE EXTRACT"] + rival["TEAM 1: HARDWARE WHOLE DRAFT"]
    t2_wd = rival["TEAM 2: MARKETING EXTRACT"] + rival["TEAM 2: MARKETING WHOLE DRAFT"]
    t1_md = rival["TEAM 1: HARDWARE EXTRACT"] + rival["TEAM 1: HARDWARE MANUAL DEPS"]
    t2_md = rival["TEAM 2: MARKETING EXTRACT"] + rival["TEAM 2: MARKETING MANUAL DEPS"]
    shared_rival_engine = rival["RIVAL ENGINE CORE"] + rival["RIVAL RANGE-DIFF EXTENSION"]

    return {
        "shared_engine_loc_team_must_build_and_own": {
            "reissue_native": 0,
            "rival_matched_engine_core": rival["RIVAL ENGINE CORE"],
            "rival_matched_range_diff_extension": rival["RIVAL RANGE-DIFF EXTENSION"],
            "rival_matched_total_shared_engine": shared_rival_engine,
        },
        "per_workflow_and_coordinator_loc": {
            "reissue_native": {
                "team1_hardware": study["REISSUE TEAM 1: HARDWARE PROCUREMENT"],
                "team2_marketing": study["REISSUE TEAM 2: MARKETING PROCUREMENT"],
                "two_team_total": study["REISSUE TEAM 1: HARDWARE PROCUREMENT"] + study["REISSUE TEAM 2: MARKETING PROCUREMENT"],
            },
            "rival_matched_whole_draft": {
                "coordinator": rival["RIVAL COORDINATOR"],
                "team1_hardware": t1_wd,
                "team2_marketing": t2_wd,
                "adapters_only_total": rival["RIVAL COORDINATOR"] + t1_wd + t2_wd,
                "total_including_shared_engine": shared_rival_engine + rival["RIVAL COORDINATOR"] + t1_wd + t2_wd,
            },
            "rival_matched_manual_deps": {
                "coordinator": rival["RIVAL COORDINATOR"],
                "team1_hardware": t1_md,
                "team2_marketing": t2_md,
                "adapters_only_total": rival["RIVAL COORDINATOR"] + t1_md + t2_md,
                "total_including_shared_engine": shared_rival_engine + rival["RIVAL COORDINATOR"] + t1_md + t2_md,
            },
        },
        "manual_dependency_sites": {
            "reissue_native": 0,
            "rival_matched_whole_draft": 3,  # 2 manual fact extractors + 1 owned SQLite engine/range-diff surface
            "rival_matched_manual_deps": 9,  # 2 manual fact extractors + 6 manual step dep tuples + 1 owned engine
        },
        "m1_to_m4_maintenance_edits": {
            "M1_new_rule_preexisting_field": {"reissue_native": 0, "rival_matched_whole_draft": 0, "rival_matched_manual_deps": 0},
            "M2_new_rule_wholly_new_field": {"reissue_native": 0, "rival_matched_whole_draft": 0, "rival_matched_manual_deps": 0},
            "M3_step_reads_new_fields": {"reissue_native": 2, "rival_matched_whole_draft": 2, "rival_matched_manual_deps": 4},
            "M4_threshold_shift": {"reissue_native": 0, "rival_matched_whole_draft": 0, "rival_matched_manual_deps": 0},
        },
    }


# ---------------------------------------------------------------------------
# 4. Alternating-Order Paired Timing with Uncertainty
# ---------------------------------------------------------------------------


def _summarize(samples: list[float]) -> dict[str, float]:
    s = sorted(samples)
    med = median(s)
    if len(s) >= 4:
        q1, _, q3 = quantiles(s, n=4, method="inclusive")
        iqr = q3 - q1
    else:
        iqr = s[-1] - s[0]
    return {
        "median": round(med, 3),
        "iqr": round(iqr, 3),
        "min": round(s[0], 3),
        "max": round(s[-1], 3),
    }


def _paired_delta(a_samples: list[float], b_samples: list[float]) -> dict[str, float | int]:
    """Paired (a - b) across rounds: negative means a (reissue) is faster."""
    deltas = [a - b for a, b in zip(a_samples, b_samples, strict=True)]
    ratios = [a / max(b, 1e-6) for a, b in zip(a_samples, b_samples, strict=True)]
    stats = _summarize(deltas)
    return {
        **stats,
        "median_ratio_a_over_b": round(median(ratios), 3),
        "a_faster_rounds": sum(1 for d in deltas if d < 0),
        "total_rounds": len(deltas),
    }


def _build_scaled_workload(count: int) -> list[HardwarePO | MarketingPO]:
    """Build realistic two-team workload spanning all hardware and marketing amount tiers."""
    records = scaled_records(count)
    hw_amounts = (180_000, 340_000, 620_000, 1_400_000, 3_100_000)
    hw_seen = 0
    for idx, rec in enumerate(records):
        if isinstance(rec, HardwarePO):
            amt = 760_000 if (hw_seen % 150 == 17) else hw_amounts[hw_seen % len(hw_amounts)]
            records[idx] = replace(rec, amount_cents=amt)
            hw_seen += 1
    return records


def _sqlite_storage(conn: sqlite3.Connection) -> dict[str, int]:
    str_p = conn.execute("SELECT count(*) FROM postings").fetchone()[0]
    num_p = conn.execute("SELECT count(*) FROM num_postings").fetchone()[0]
    pages = conn.execute("PRAGMA page_count").fetchone()[0]
    psize = conn.execute("PRAGMA page_size").fetchone()[0]
    return {"str_postings": str_p, "num_postings": num_p, "db_bytes": pages * psize}


def run_paired_benchmark(
    *,
    count: int = 2_000,
    rounds: int = 8,
    work_rounds: int = 0,
    on_disk: bool = False,
) -> dict:
    """Alternating-order paired benchmark with wall & CPU uncertainty across 7 cutovers + restart."""
    records = _build_scaled_workload(count)
    keys_all = [r.po_id if isinstance(r, HardwarePO) else r.request_id for r in records]

    oracle = IndependentOracle()
    oracle.load(records, POL_V1, DAY_0)
    cutovers = [
        ("E1_export_freeze", POL_V2, None),
        ("E3_saas_privacy", POL_V3, None),
        ("M1_preexisting_fields", POL_M1, None),
        ("M4_shift_5k_to_7_5k", POL_M4, None),
        ("M4b_narrow_shift_7_5k_to_7_7k", POL_M4B, None),
        ("M4c_broad_nearly_everyone", POL_M4C_BROAD, None),
        ("E4_day_expire", POL_M4C_BROAD, DAY_EXPIRE),
    ]
    expected_changes = {label: len(oracle.approve(pol, day_arg)) for label, pol, day_arg in cutovers}
    if expected_changes["M4c_broad_nearly_everyone"] < int(0.65 * count):
        raise AssertionError(
            f"broad cutover only touched {expected_changes['M4c_broad_nearly_everyone']} of {count} cases"
        )
    restart_sample_keys = keys_all[:200]

    method_names = ("reissue_native", "rival_matched_whole_draft", "rival_matched_manual_deps")
    phases = (
        "load_draft",
        "sparse_cutovers",
        "threshold_m4_m4b",
        "broad_m4c",
        "all_7_cutovers",
        "redraft",
        "cutover_plus_redraft",
        "disk_restart",
    )
    wall: dict[str, dict[str, list[float]]] = {m: {p: [] for p in phases} for m in method_names}
    cpu: dict[str, dict[str, list[float]]] = {m: {p: [] for p in phases} for m in method_names}
    orders: list[list[str]] = []
    candidates_recorded: dict[str, dict[str, int]] = {}
    step_totals: dict[str, int] = {}
    storage_stats: dict[str, dict[str, int]] = {}

    for r_idx in range(rounds):
        order = list(method_names[r_idx % 3:] + method_names[:r_idx % 3])
        orders.append(order)
        with tempfile.TemporaryDirectory() as td:
            for name in order:
                db_path = str(Path(td) / f"{name}.sqlite") if on_disk else ":memory:"

                def _make(path: str):
                    if name == "reissue_native":
                        return ReissuePublicRunner(path, work_rounds=work_rounds)
                    mode = "whole_draft" if name == "rival_matched_whole_draft" else "manual_deps"
                    return MatchedRivalIntegration(path, mode=mode, work_rounds=work_rounds)

                sys = _make(db_path)
                is_reissue = name == "reissue_native"

                w0, c0 = perf_counter_ns(), process_time_ns()
                sys.load(records, POL_V1 if is_reissue else _to_rival_rules(POL_V1), DAY_0)
                for k in keys_all:
                    sys.draft(k)
                w1, c1 = perf_counter_ns(), process_time_ns()
                wall[name]["load_draft"].append((w1 - w0) / 1e6)
                cpu[name]["load_draft"].append((c1 - c0) / 1e6)

                conn = sys.app.db._db if is_reissue else sys.engine._db
                storage_stats[name] = _sqlite_storage(conn)
                sys.meter.reset()

                sp_w = sp_c = m4_w = m4_c = br_w = br_c = rd_w = rd_c = 0
                cand_map: dict[str, int] = {}
                for label, pol, day_arg in cutovers:
                    pol_arg = pol if is_reissue else _to_rival_rules(pol)
                    tw0, tc0 = perf_counter_ns(), process_time_ns()
                    plan, _ = sys.preview(pol_arg, day_arg)
                    sys.approve(pol_arg, plan.token, day_arg, by="ops")
                    tw1, tc1 = perf_counter_ns(), process_time_ns()
                    if len(plan.changes) != expected_changes[label]:
                        raise AssertionError(f"{name} {label}: {len(plan.changes)} != {expected_changes[label]}")
                    cand_map[label] = plan.candidates * 2
                    dw, dc = tw1 - tw0, tc1 - tc0
                    if label in ("M4_shift_5k_to_7_5k", "M4b_narrow_shift_7_5k_to_7_7k"):
                        m4_w += dw
                        m4_c += dc
                    elif label == "M4c_broad_nearly_everyone":
                        br_w += dw
                        br_c += dc
                    else:
                        sp_w += dw
                        sp_c += dc

                    rw0, rc0 = perf_counter_ns(), process_time_ns()
                    for ch in plan.changes:
                        sys.draft(ch.key)
                    rw1, rc1 = perf_counter_ns(), process_time_ns()
                    rd_w += rw1 - rw0
                    rd_c += rc1 - rc0

                candidates_recorded[name] = cand_map
                step_totals[name] = sum(sys.meter.snapshot().values())

                all_w = sp_w + m4_w + br_w
                all_c = sp_c + m4_c + br_c
                wall[name]["sparse_cutovers"].append(sp_w / 1e6)
                cpu[name]["sparse_cutovers"].append(sp_c / 1e6)
                wall[name]["threshold_m4_m4b"].append(m4_w / 1e6)
                cpu[name]["threshold_m4_m4b"].append(m4_c / 1e6)
                wall[name]["broad_m4c"].append(br_w / 1e6)
                cpu[name]["broad_m4c"].append(br_c / 1e6)
                wall[name]["all_7_cutovers"].append(all_w / 1e6)
                cpu[name]["all_7_cutovers"].append(all_c / 1e6)
                wall[name]["redraft"].append(rd_w / 1e6)
                cpu[name]["redraft"].append(rd_c / 1e6)
                wall[name]["cutover_plus_redraft"].append((all_w + rd_w) / 1e6)
                cpu[name]["cutover_plus_redraft"].append((all_c + rd_c) / 1e6)

                sys.close()

                # On-disk cold restart + attach + redraft 200 pending cases
                if on_disk:
                    rs_w0, rs_c0 = perf_counter_ns(), process_time_ns()
                    reopened = _make(db_path)
                    reopened.attach(records)
                    _ = reopened.pending()
                    for k in restart_sample_keys:
                        reopened.draft(k)
                    rs_w1, rs_c1 = perf_counter_ns(), process_time_ns()
                    reopened.close()
                    wall[name]["disk_restart"].append((rs_w1 - rs_w0) / 1e6)
                    cpu[name]["disk_restart"].append((rs_c1 - rs_c0) / 1e6)
                else:
                    wall[name]["disk_restart"].append(0.0)
                    cpu[name]["disk_restart"].append(0.0)

    # Confirm exact candidate parity across all 3 matched systems!
    assert (
        candidates_recorded["reissue_native"]
        == candidates_recorded["rival_matched_whole_draft"]
        == candidates_recorded["rival_matched_manual_deps"]
    ), f"Matched indexing candidate mismatch: {candidates_recorded}"

    return {
        "cases": count,
        "rounds": rounds,
        "work_rounds_per_upstream_step": work_rounds,
        "on_disk_sqlite": on_disk,
        "round_orders": orders,
        "changes_by_cutover": expected_changes,
        "matched_candidates_preview_plus_approve": candidates_recorded["reissue_native"],
        "storage_after_load": storage_stats,
        "post_setup_total_steps": step_totals,
        "wall_ms": {m: {p: _summarize(wall[m][p]) for p in phases} for m in method_names},
        "cpu_ms": {m: {p: _summarize(cpu[m][p]) for p in phases} for m in method_names},
        "paired_delta_reissue_minus_rival_whole_draft_wall_ms": {
            p: _paired_delta(wall["reissue_native"][p], wall["rival_matched_whole_draft"][p]) for p in phases
        },
        "paired_delta_reissue_minus_rival_manual_deps_wall_ms": {
            p: _paired_delta(wall["reissue_native"][p], wall["rival_matched_manual_deps"][p]) for p in phases
        },
    }


def run_breakeven_sweep(*, count: int = 1_000, rounds: int = 3) -> list[dict]:
    """Find the exact per-step CPU cost (µs) where Reissue's tracing overtakes whole_draft."""
    rows = []
    for wr in (0, 25, 100, 300):
        # Measure actual µs per single upstream step call at this work_rounds setting
        t0 = perf_counter_ns()
        for i in range(200):
            deterministic_step_work(f"cal:{i}", wr)
        us_per_step = round(((perf_counter_ns() - t0) / 200) / 1e3, 2)
        res = run_paired_benchmark(count=count, rounds=rounds, work_rounds=wr, on_disk=False)
        rows.append(
            {
                "work_rounds": wr,
                "measured_us_per_upstream_step": us_per_step,
                "reissue_cutover_plus_redraft_ms": res["wall_ms"]["reissue_native"]["cutover_plus_redraft"]["median"],
                "rival_whole_draft_cutover_plus_redraft_ms": res["wall_ms"]["rival_matched_whole_draft"]["cutover_plus_redraft"]["median"],
                "rival_manual_deps_cutover_plus_redraft_ms": res["wall_ms"]["rival_matched_manual_deps"]["cutover_plus_redraft"]["median"],
                "reissue_redraft_ms": res["wall_ms"]["reissue_native"]["redraft"]["median"],
                "rival_whole_draft_redraft_ms": res["wall_ms"]["rival_matched_whole_draft"]["redraft"]["median"],
                "reissue_beats_whole_draft_on_redraft": (
                    res["wall_ms"]["reissue_native"]["redraft"]["median"]
                    < res["wall_ms"]["rival_matched_whole_draft"]["redraft"]["median"]
                ),
                "reissue_beats_whole_draft_total": (
                    res["wall_ms"]["reissue_native"]["cutover_plus_redraft"]["median"]
                    < res["wall_ms"]["rival_matched_whole_draft"]["cutover_plus_redraft"]["median"]
                ),
            }
        )
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=int, default=2_000)
    parser.add_argument("--rounds", type=int, default=8)
    parser.add_argument("--moderate-work-rounds", type=int, default=300)
    args = parser.parse_args()

    out = {
        "static_maintenance": measure_static_maintenance(),
        "awkward_boundaries": run_awkward_boundaries_check(),
        "functional_and_mistakes": run_functional_and_mistakes(),
        "paired_inexpensive_memory": run_paired_benchmark(
            count=args.cases, rounds=args.rounds, work_rounds=0, on_disk=False
        ),
        "paired_inexpensive_disk_and_restart": run_paired_benchmark(
            count=args.cases, rounds=max(4, args.rounds // 2), work_rounds=0, on_disk=True
        ),
        "paired_moderate_work_memory": run_paired_benchmark(
            count=args.cases, rounds=max(4, args.rounds // 2), work_rounds=args.moderate_work_rounds, on_disk=False
        ),
        "breakeven_sweep": run_breakeven_sweep(count=min(1_000, args.cases), rounds=3),
    }
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
