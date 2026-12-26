"""Two-team purchase approval integrated onto Reissue via the minimal bridge.

Compare the Team 1 and Team 2 bindings below directly against raw_reissue.py
and indexed_rival.py.
"""

from __future__ import annotations

from dataclasses import replace

from .bridge import OrgCompiler, StepContext, TeamSpec
from .oracle import PolicyRule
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
    hardware_amount_band,
    marketing_spend_band,
)


# --- TEAM 1: HARDWARE PROCUREMENT ---


def hardware_team_spec(meter: StepMeter, threshold_box: list[int]) -> TeamSpec:
    return TeamSpec(
        kind="hardware_po",
        record_type=HardwarePO,
        key_of=lambda po: po.po_id,
        date_of=lambda po: po.requested_on,
        owner_of=lambda po: po.buyer,
        set_owner=lambda po, owner: replace(po, buyer=owner),
        derived_facts=lambda po: {
            "amount_band": hardware_amount_band(po.amount_cents, mid_threshold_cents=threshold_box[0])
        },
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


# --- TEAM 2: MARKETING PROCUREMENT ---


def marketing_team_spec(meter: StepMeter) -> TeamSpec:
    return TeamSpec(
        kind="marketing_po",
        record_type=MarketingPO,
        key_of=lambda po: po.request_id,
        date_of=lambda po: po.submitted_on,
        owner_of=lambda po: po.coordinator,
        set_owner=lambda po, owner: replace(po, coordinator=owner),
        derived_facts=lambda po: {"spend_band": marketing_spend_band(po.spend_cents)},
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


# --- BRIDGE INTEGRATION WRAPPER ---


class BridgedReissueIntegration:
    """Thin facade matching the benchmark harness interface."""

    def __init__(self, db_path: str = ":memory:", *, mid_threshold_cents: int = 500_000):
        self.meter = StepMeter()
        self._threshold_box = [mid_threshold_cents]
        self.compiler = OrgCompiler(db_path)
        self.compiler.register_team(hardware_team_spec(self.meter, self._threshold_box))
        self.compiler.register_team(marketing_team_spec(self.meter))

    def close(self) -> None:
        self.compiler.close()

    def upgrade_step_code(self, code_version: int) -> None:
        """Maintenance Change M3: swap only the changed functions; quote/budget stay cached."""
        if code_version < 2:
            return
        meter = self.meter
        self.compiler.update_team_steps(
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
        self.compiler.update_team_steps(
            "marketing_po",
            {
                "brief": lambda ctx: build_marketing_brief_v2(
                    ctx.key, ctx.on, ctx.owner, ctx.record.campaign_code, ctx.record.agency.region,
                    ctx.step("budget"), ctx.step("legal"), ctx.outcome, ctx.rules, meter=meter,
                ),
            },
        )

    def load(self, records, rules: tuple[PolicyRule, ...], today: str) -> None:
        self.compiler.load(records, rules, today)

    def add(self, rec):
        return self.compiler.add(rec)

    def revise(self, rec, version: int):
        return self.compiler.revise(rec, version)

    def transfer(self, key: str, version: int, owner: str):
        return self.compiler.transfer(key, version, owner)

    def finish(self, key: str, version: int):
        return self.compiler.finish(key, version)

    def draft(self, key: str) -> ApprovalPacket | None:
        return self.compiler.draft(key).value

    def preview(self, rules: tuple[PolicyRule, ...], today: str | None = None):
        plan, renders = self.compiler.preview(rules, today)
        return plan, {k: r.value for k, r in renders.items()}

    def approve(self, rules: tuple[PolicyRule, ...], token: str, today: str | None = None, *, by: str):
        return self.compiler.approve(rules, token, today, by=by)

    def get(self, key: str):
        return self.compiler.get(key)

    def pending(self):
        return self.compiler.pending()

    def migrate_hardware_threshold(self, new_threshold_cents: int) -> int:
        self._threshold_box[0] = new_threshold_cents
        return self.compiler.migrate_kind("hardware_po")
