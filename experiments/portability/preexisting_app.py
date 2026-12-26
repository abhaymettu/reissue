"""Preexisting two-team purchase approval application code.

This module represents application code an outside organization already owns
before introducing either Reissue or a custom indexed rules workflow.
Neither integration may modify this file.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field


# ---------------------------------------------------------------------------
# Shared domain output and measurement helper
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ApprovalPacket:
    request_key: str
    team: str
    owner: str
    decision: str
    queue: str
    total_cents: int
    summary: str
    citing_rules: tuple[str, ...]


class StepMeter:
    """Counts invocations of preexisting domain functions without altering logic."""

    def __init__(self):
        self.counts: Counter[str] = Counter()

    def record(self, name: str) -> None:
        self.counts[name] += 1

    def reset(self) -> None:
        self.counts.clear()

    def snapshot(self) -> dict[str, int]:
        return dict(sorted(self.counts.items()))


# ---------------------------------------------------------------------------
# Team 1: IT / Engineering Hardware Procurement
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LineItem:
    sku: str
    qty: int
    unit_cents: int
    taxable: bool = True


@dataclass(frozen=True)
class VendorInfo:
    vendor_id: str
    country: str | None = None
    tier: str | None = None
    sanctions_checked: bool | None = None


@dataclass(frozen=True)
class HardwarePO:
    po_id: str
    requested_on: str
    buyer: str
    cost_center: str
    amount_cents: int
    line_items: tuple[LineItem, ...]
    tax_rate_bps: int
    vendor: VendorInfo
    category: str | None = None
    urgent: bool = False
    security_review: str | None = None
    extra_attrs: dict[str, str | int | bool | None] = field(default_factory=dict)


@dataclass(frozen=True)
class Quote:
    subtotal_cents: int
    tax_cents: int
    total_cents: int
    item_count: int


@dataclass(frozen=True)
class ComplianceReport:
    vendor_id: str
    flags: tuple[str, ...]
    cleared: bool


def compute_quote(
    line_items: tuple[LineItem, ...],
    tax_rate_bps: int,
    meter: StepMeter | None = None,
) -> Quote:
    """Preexisting financial calculator. Independent of approval routing."""
    if meter is not None:
        meter.record("hw.quote")
    subtotal = sum(item.qty * item.unit_cents for item in line_items)
    taxable = sum(item.qty * item.unit_cents for item in line_items if item.taxable)
    tax = (taxable * tax_rate_bps + 5_000) // 10_000
    return Quote(
        subtotal_cents=subtotal,
        tax_cents=tax,
        total_cents=subtotal + tax,
        item_count=sum(item.qty for item in line_items),
    )


def assess_vendor_compliance(
    vendor: VendorInfo,
    category: str | None,
    security_review: str | None,
    meter: StepMeter | None = None,
) -> ComplianceReport:
    """Preexisting vendor check (v1). Reads vendor.vendor_id, country, tier, category, security_review."""
    if meter is not None:
        meter.record("hw.compliance")
    flags: list[str] = []
    if vendor.country is None:
        flags.append("missing_country")
    elif vendor.country == "restricted":
        flags.append("restricted_country")
    if vendor.tier == "unverified":
        flags.append("unverified_vendor")
    if category == "compute" and security_review != "passed":
        flags.append("compute_security_pending")
    return ComplianceReport(
        vendor_id=vendor.vendor_id,
        flags=tuple(flags),
        cleared=not flags,
    )


def assess_vendor_compliance_v2(
    vendor: VendorInfo,
    category: str | None,
    security_review: str | None,
    meter: StepMeter | None = None,
) -> ComplianceReport:
    """Maintenance Change M3: compliance check now also reads vendor.sanctions_checked."""
    if meter is not None:
        meter.record("hw.compliance")
    flags: list[str] = []
    if vendor.country is None:
        flags.append("missing_country")
    elif vendor.country == "restricted":
        flags.append("restricted_country")
    if vendor.tier == "unverified":
        flags.append("unverified_vendor")
    if category == "compute" and security_review != "passed":
        flags.append("compute_security_pending")
    if vendor.sanctions_checked is not True:
        flags.append("sanctions_unverified")
    return ComplianceReport(
        vendor_id=vendor.vendor_id,
        flags=tuple(flags),
        cleared=not flags,
    )


_HW_QUEUES = {
    "auto_approve": "erp-auto-po",
    "manager_signoff": "eng-managers",
    "vp_signoff": "eng-vp-desk",
    "cfo_export_review": "cfo-export-control",
    "vendor_risk_review": "procurement-risk",
}


def build_hardware_packet(
    po_id: str,
    requested_on: str,
    buyer: str,
    cost_center: str,
    quote: Quote,
    compliance: ComplianceReport,
    decision: str,
    citing_rules: tuple[str, ...],
    meter: StepMeter | None = None,
) -> ApprovalPacket:
    """Preexisting packet builder (v1)."""
    if meter is not None:
        meter.record("hw.packet")
    queue = _HW_QUEUES[decision]
    dollars = f"${quote.total_cents // 100}.{quote.total_cents % 100:02d}"
    flag_text = ",".join(compliance.flags) if compliance.flags else "clean"
    summary = (
        f"PO {po_id} ({requested_on}) cc={cost_center} buyer={buyer} "
        f"total={dollars} compliance={flag_text} -> {decision} [{','.join(citing_rules)}]"
    )
    return ApprovalPacket(
        request_key=po_id,
        team="hardware",
        owner=buyer,
        decision=decision,
        queue=queue,
        total_cents=quote.total_cents,
        summary=summary,
        citing_rules=citing_rules,
    )


def build_hardware_packet_v2(
    po_id: str,
    requested_on: str,
    buyer: str,
    cost_center: str,
    urgent: bool,
    quote: Quote,
    compliance: ComplianceReport,
    decision: str,
    citing_rules: tuple[str, ...],
    meter: StepMeter | None = None,
) -> ApprovalPacket:
    """Maintenance Change M3: packet builder now also reads po.urgent."""
    if meter is not None:
        meter.record("hw.packet")
    queue = _HW_QUEUES[decision]
    dollars = f"${quote.total_cents // 100}.{quote.total_cents % 100:02d}"
    flag_text = ",".join(compliance.flags) if compliance.flags else "clean"
    prefix = "[EXPEDITE] " if urgent else ""
    summary = (
        f"{prefix}PO {po_id} ({requested_on}) cc={cost_center} buyer={buyer} "
        f"total={dollars} compliance={flag_text} -> {decision} [{','.join(citing_rules)}]"
    )
    return ApprovalPacket(
        request_key=po_id,
        team="hardware",
        owner=buyer,
        decision=decision,
        queue=queue,
        total_cents=quote.total_cents,
        summary=summary,
        citing_rules=citing_rules,
    )


# ---------------------------------------------------------------------------
# Team 2: Marketing / Agency & SaaS Spend
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Deliverable:
    name: str
    fee_cents: int
    agency_markup_bps: int = 0


@dataclass(frozen=True)
class AgencyInfo:
    agency_id: str
    region: str | None = None
    msa_on_file: bool | None = None
    uses_customer_data: bool | None = None


@dataclass(frozen=True)
class MarketingPO:
    request_id: str
    submitted_on: str
    coordinator: str
    campaign_code: str
    spend_cents: int
    deliverables: tuple[Deliverable, ...]
    quarter: str
    agency: AgencyInfo
    channel: str | None = None
    extra_attrs: dict[str, str | int | bool | None] = field(default_factory=dict)


@dataclass(frozen=True)
class BudgetBreakdown:
    base_cents: int
    markup_cents: int
    total_cents: int
    quarter: str


@dataclass(frozen=True)
class LegalCheck:
    agency_id: str
    needs_dpa: bool
    missing_msa: bool


def compute_campaign_budget(
    deliverables: tuple[Deliverable, ...],
    quarter: str,
    meter: StepMeter | None = None,
) -> BudgetBreakdown:
    """Preexisting campaign budget rollup. Independent of approval routing."""
    if meter is not None:
        meter.record("mkt.budget")
    base = sum(d.fee_cents for d in deliverables)
    markup = sum((d.fee_cents * d.agency_markup_bps + 5_000) // 10_000 for d in deliverables)
    return BudgetBreakdown(
        base_cents=base,
        markup_cents=markup,
        total_cents=base + markup,
        quarter=quarter,
    )


def check_legal_readiness(
    agency: AgencyInfo,
    channel: str | None,
    meter: StepMeter | None = None,
) -> LegalCheck:
    """Preexisting legal check for agency/SaaS requests."""
    if meter is not None:
        meter.record("mkt.legal")
    needs_dpa = bool(agency.uses_customer_data) or channel == "saas"
    missing_msa = agency.msa_on_file is not True
    return LegalCheck(
        agency_id=agency.agency_id,
        needs_dpa=needs_dpa,
        missing_msa=missing_msa,
    )


_MKT_QUEUES = {
    "auto_approve": "mkt-auto-pay",
    "director_signoff": "mkt-directors",
    "privacy_review": "privacy-counsel",
    "legal_hold": "commercial-legal",
}


def build_marketing_brief(
    request_id: str,
    submitted_on: str,
    coordinator: str,
    campaign_code: str,
    budget: BudgetBreakdown,
    legal: LegalCheck,
    decision: str,
    citing_rules: tuple[str, ...],
    meter: StepMeter | None = None,
) -> ApprovalPacket:
    """Preexisting marketing approval brief builder (v1)."""
    if meter is not None:
        meter.record("mkt.brief")
    queue = _MKT_QUEUES[decision]
    dollars = f"${budget.total_cents // 100}.{budget.total_cents % 100:02d}"
    legal_tag = "dpa" if legal.needs_dpa else "std"
    if legal.missing_msa:
        legal_tag += "+no-msa"
    summary = (
        f"MKT {request_id} ({submitted_on}) {campaign_code}/{budget.quarter} "
        f"coord={coordinator} total={dollars} legal={legal_tag} "
        f"-> {decision} [{','.join(citing_rules)}]"
    )
    return ApprovalPacket(
        request_key=request_id,
        team="marketing",
        owner=coordinator,
        decision=decision,
        queue=queue,
        total_cents=budget.total_cents,
        summary=summary,
        citing_rules=citing_rules,
    )


def build_marketing_brief_v2(
    request_id: str,
    submitted_on: str,
    coordinator: str,
    campaign_code: str,
    region: str | None,
    budget: BudgetBreakdown,
    legal: LegalCheck,
    decision: str,
    citing_rules: tuple[str, ...],
    meter: StepMeter | None = None,
) -> ApprovalPacket:
    """Maintenance Change M3 on Team 2: brief now also reads agency.region."""
    if meter is not None:
        meter.record("mkt.brief")
    queue = _MKT_QUEUES[decision]
    dollars = f"${budget.total_cents // 100}.{budget.total_cents % 100:02d}"
    legal_tag = "dpa" if legal.needs_dpa else "std"
    if legal.missing_msa:
        legal_tag += "+no-msa"
    region_tag = region or "unknown-region"
    summary = (
        f"MKT {request_id} ({submitted_on}) {campaign_code}/{budget.quarter} "
        f"region={region_tag} coord={coordinator} total={dollars} legal={legal_tag} "
        f"-> {decision} [{','.join(citing_rules)}]"
    )
    return ApprovalPacket(
        request_key=request_id,
        team="marketing",
        owner=coordinator,
        decision=decision,
        queue=queue,
        total_cents=budget.total_cents,
        summary=summary,
        citing_rules=citing_rules,
    )


# ---------------------------------------------------------------------------
# Band helpers used by discrete-string rule representations
# ---------------------------------------------------------------------------


def hardware_amount_band(amount_cents: int, *, mid_threshold_cents: int = 500_000) -> str:
    if amount_cents < mid_threshold_cents:
        return "under_mid"
    if amount_cents < 2_500_000:
        return "mid_to_25k"
    return "25k_plus"


def marketing_spend_band(spend_cents: int) -> str:
    return "under_2500" if spend_cents < 250_000 else "2500_plus"
