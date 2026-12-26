"""Baseline integration using only today's public Reissue API (no bridge).

Demonstrates the exact bespoke glue an outside team must write to connect
preexisting typed Python purchase-approval code across two teams to
reissue.Ledger and reissue.Workflow.
"""

from __future__ import annotations

import json
from dataclasses import asdict

from reissue import Case, Change, Ledger, NeedsReview, Preview, Proposal, Rule, Stale, Workflow

from .oracle import PolicyRule, record_key, with_owner
from .preexisting_app import (
    ApprovalPacket,
    BudgetBreakdown,
    ComplianceReport,
    Deliverable,
    HardwarePO,
    LegalCheck,
    LineItem,
    MarketingPO,
    Quote,
    StepMeter,
    VendorInfo,
    AgencyInfo,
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


# --- SHARED GLUE ---


def to_reissue_rules(rules: tuple[PolicyRule, ...]) -> tuple[Rule, ...]:
    """Convert domain policy rules into Reissue Rules. Rejects numeric ranges."""
    out = []
    for r in rules:
        if r.ranges:
            raise ValueError(
                f"Reissue Rule.when only supports exact string equality; cannot represent range predicates on {r.key}"
            )
        out.append(
            Rule(
                key=r.key,
                kind=r.kind,
                outcome=r.outcome,
                when=dict(r.when),
                start=r.start,
                end=r.end,
                priority=r.priority,
                since=r.since,
                until=r.until,
            )
        )
    return tuple(out)


def _bool_str(val: bool) -> str:
    return "true" if val else "false"


def _add_extra_attrs(facts: dict[str, str], extra: dict[str, str | int | bool | None]) -> None:
    for k, v in extra.items():
        if v is None:
            continue
        facts[f"extra_attrs.{k}"] = _bool_str(v) if isinstance(v, bool) else str(v)


# --- TEAM 1: HARDWARE PROCUREMENT ---


def hardware_to_case(
    po: HardwarePO,
    *,
    minimal_projection: bool = False,
    mid_threshold_cents: int = 500_000,
) -> Case:
    """Manually flatten HardwarePO into Reissue's string-only Case.facts."""
    facts: dict[str, str] = {
        "cost_center": po.cost_center,
        "amount_cents": str(po.amount_cents),
        "amount_band": hardware_amount_band(po.amount_cents, mid_threshold_cents=mid_threshold_cents),
        "tax_rate_bps": str(po.tax_rate_bps),
        "vendor.vendor_id": po.vendor.vendor_id,
        # Reissue.Workflow cannot hold typed tuples; must serialize line items into facts.
        "_line_items_json": json.dumps([asdict(i) for i in po.line_items], separators=(",", ":")),
    }
    if po.category is not None:
        facts["category"] = po.category
    if po.vendor.country is not None:
        facts["vendor.country"] = po.vendor.country
    if po.security_review is not None:
        facts["security_review"] = po.security_review
    if not minimal_projection:
        facts["urgent"] = _bool_str(po.urgent)
        if po.vendor.tier is not None:
            facts["vendor.tier"] = po.vendor.tier
        if po.vendor.sanctions_checked is not None:
            facts["vendor.sanctions_checked"] = _bool_str(po.vendor.sanctions_checked)
        _add_extra_attrs(facts, po.extra_attrs)
    return Case(po.po_id, "hardware_po", po.requested_on, facts, po.buyer)


def make_hardware_workflow(meter: StepMeter, *, code_version: int = 1) -> Workflow:
    """Wrap preexisting typed HardwarePO functions into Reissue string-only steps."""

    def quote_step(ctx) -> str:
        raw_items = json.loads(ctx.fact("_line_items_json") or "[]")
        items = tuple(LineItem(**item) for item in raw_items)
        tax_bps = int(ctx.fact("tax_rate_bps") or "0")
        q = compute_quote(items, tax_bps, meter=meter)
        return json.dumps(asdict(q), separators=(",", ":"))

    def compliance_step(ctx) -> str:
        sanctions_raw = ctx.fact("vendor.sanctions_checked") if code_version >= 2 else None
        sanctions = None if sanctions_raw is None else (sanctions_raw == "true")
        vendor = VendorInfo(
            vendor_id=ctx.fact("vendor.vendor_id") or "",
            country=ctx.fact("vendor.country"),
            tier=ctx.fact("vendor.tier"),
            sanctions_checked=sanctions,
        )
        fn = assess_vendor_compliance if code_version == 1 else assess_vendor_compliance_v2
        rep = fn(vendor, ctx.fact("category"), ctx.fact("security_review"), meter=meter)
        return json.dumps(asdict(rep), separators=(",", ":"))

    def core_step(ctx) -> str:
        # Workflow.Inputs does not expose case.key, case.on, case.owner, or verdict.rules.
        # Compute a string payload of the inputs Workflow CAN track; final packet assembly
        # still has to happen outside Workflow with manual owner/rules checking.
        payload = {
            "quote": json.loads(ctx.step("quote")),
            "compliance": json.loads(ctx.step("compliance")),
            "cost_center": ctx.fact("cost_center"),
            "outcome": ctx.outcome(),
        }
        if code_version >= 2:
            payload["urgent"] = ctx.fact("urgent") == "true"
        return json.dumps(payload, separators=(",", ":"))

    return Workflow(
        output="core",
        steps={"quote": quote_step, "compliance": compliance_step, "core": core_step},
    )


def assemble_hardware_packet(
    proposal: Proposal,
    verdict,
    core_json: str,
    meter: StepMeter,
    *,
    code_version: int = 1,
) -> ApprovalPacket:
    data = json.loads(core_json)
    q = Quote(**data["quote"])
    comp = ComplianceReport(
        vendor_id=data["compliance"]["vendor_id"],
        flags=tuple(data["compliance"]["flags"]),
        cleared=data["compliance"]["cleared"],
    )
    if code_version == 1:
        return build_hardware_packet(
            proposal.case.key,
            proposal.case.on,
            proposal.case.owner,
            data["cost_center"],
            q,
            comp,
            verdict.outcome,
            verdict.rules,
            meter=meter,
        )
    return build_hardware_packet_v2(
        proposal.case.key,
        proposal.case.on,
        proposal.case.owner,
        data["cost_center"],
        data["urgent"],
        q,
        comp,
        verdict.outcome,
        verdict.rules,
        meter=meter,
    )


# --- TEAM 2: MARKETING PROCUREMENT ---


def marketing_to_case(
    po: MarketingPO,
    *,
    minimal_projection: bool = False,
) -> Case:
    """Manually flatten MarketingPO into Reissue's string-only Case.facts."""
    facts: dict[str, str] = {
        "campaign_code": po.campaign_code,
        "spend_cents": str(po.spend_cents),
        "spend_band": marketing_spend_band(po.spend_cents),
        "quarter": po.quarter,
        "agency.agency_id": po.agency.agency_id,
        "_deliverables_json": json.dumps([asdict(d) for d in po.deliverables], separators=(",", ":")),
    }
    if po.channel is not None:
        facts["channel"] = po.channel
    if po.agency.uses_customer_data is not None:
        facts["agency.uses_customer_data"] = _bool_str(po.agency.uses_customer_data)
    if not minimal_projection:
        if po.agency.region is not None:
            facts["agency.region"] = po.agency.region
        if po.agency.msa_on_file is not None:
            facts["agency.msa_on_file"] = _bool_str(po.agency.msa_on_file)
        _add_extra_attrs(facts, po.extra_attrs)
    return Case(po.request_id, "marketing_po", po.submitted_on, facts, po.coordinator)


def make_marketing_workflow(meter: StepMeter, *, code_version: int = 1) -> Workflow:
    """Wrap preexisting typed MarketingPO functions into Reissue string-only steps."""

    def budget_step(ctx) -> str:
        raw = json.loads(ctx.fact("_deliverables_json") or "[]")
        deliverables = tuple(Deliverable(**d) for d in raw)
        b = compute_campaign_budget(deliverables, ctx.fact("quarter") or "", meter=meter)
        return json.dumps(asdict(b), separators=(",", ":"))

    def legal_step(ctx) -> str:
        msa_raw = ctx.fact("agency.msa_on_file")
        data_raw = ctx.fact("agency.uses_customer_data")
        agency = AgencyInfo(
            agency_id=ctx.fact("agency.agency_id") or "",
            region=ctx.fact("agency.region"),
            msa_on_file=None if msa_raw is None else (msa_raw == "true"),
            uses_customer_data=None if data_raw is None else (data_raw == "true"),
        )
        rep = check_legal_readiness(agency, ctx.fact("channel"), meter=meter)
        return json.dumps(asdict(rep), separators=(",", ":"))

    def core_step(ctx) -> str:
        payload = {
            "budget": json.loads(ctx.step("budget")),
            "legal": json.loads(ctx.step("legal")),
            "campaign_code": ctx.fact("campaign_code"),
            "outcome": ctx.outcome(),
        }
        if code_version >= 2:
            payload["region"] = ctx.fact("agency.region")
        return json.dumps(payload, separators=(",", ":"))

    return Workflow(
        output="core",
        steps={"budget": budget_step, "legal": legal_step, "core": core_step},
    )


def assemble_marketing_packet(
    proposal: Proposal,
    verdict,
    core_json: str,
    meter: StepMeter,
    *,
    code_version: int = 1,
) -> ApprovalPacket:
    data = json.loads(core_json)
    b = BudgetBreakdown(**data["budget"])
    leg = LegalCheck(**data["legal"])
    if code_version == 1:
        return build_marketing_brief(
            proposal.case.key,
            proposal.case.on,
            proposal.case.owner,
            data["campaign_code"],
            b,
            leg,
            verdict.outcome,
            verdict.rules,
            meter=meter,
        )
    return build_marketing_brief_v2(
        proposal.case.key,
        proposal.case.on,
        proposal.case.owner,
        data["campaign_code"],
        data["region"],
        b,
        leg,
        verdict.outcome,
        verdict.rules,
        meter=meter,
    )


# --- COORDINATOR GLUE ---


class RawReissueIntegration:
    """Two-team integration built directly against today's public Reissue API."""

    def __init__(
        self,
        db_path: str = ":memory:",
        *,
        minimal_projection: bool = False,
        mid_threshold_cents: int = 500_000,
    ):
        self.db = Ledger(db_path)
        self.meter = StepMeter()
        self.minimal_projection = minimal_projection
        self.mid_threshold_cents = mid_threshold_cents
        self.code_version = 1
        self._hw_flow = make_hardware_workflow(self.meter, code_version=1)
        self._mkt_flow = make_marketing_workflow(self.meter, code_version=1)
        self._records: dict[str, HardwarePO | MarketingPO] = {}
        # Manual outer packet cache because Workflow.Inputs cannot read owner or verdict.rules.
        self._packet_cache: dict[str, tuple[str, str, tuple[str, ...], ApprovalPacket]] = {}

    def close(self) -> None:
        self.db.close()

    def _to_case(self, rec: HardwarePO | MarketingPO) -> Case:
        if isinstance(rec, HardwarePO):
            return hardware_to_case(
                rec,
                minimal_projection=self.minimal_projection,
                mid_threshold_cents=self.mid_threshold_cents,
            )
        return marketing_to_case(rec, minimal_projection=self.minimal_projection)

    def _flow_for(self, kind: str) -> Workflow:
        return self._hw_flow if kind == "hardware_po" else self._mkt_flow

    def _assemble(self, proposal: Proposal, verdict, core_json: str) -> ApprovalPacket:
        if proposal.case.kind == "hardware_po":
            return assemble_hardware_packet(
                proposal, verdict, core_json, self.meter, code_version=self.code_version
            )
        return assemble_marketing_packet(
            proposal, verdict, core_json, self.meter, code_version=self.code_version
        )

    def upgrade_step_code(self, code_version: int) -> None:
        """Per docs/workflows.md: when step code changes, construct new Workflow instances."""
        self.code_version = code_version
        self._hw_flow = make_hardware_workflow(self.meter, code_version=code_version)
        self._mkt_flow = make_marketing_workflow(self.meter, code_version=code_version)
        self._packet_cache.clear()

    def load(self, records, rules: tuple[PolicyRule, ...], today: str) -> None:
        cases = []
        for rec in records:
            self._records[record_key(rec)] = rec
            cases.append(self._to_case(rec))
        self.db.load(cases, to_reissue_rules(rules), today)

    def add(self, rec: HardwarePO | MarketingPO) -> Proposal:
        self._records[record_key(rec)] = rec
        return self.db.add(self._to_case(rec))

    def revise(self, rec: HardwarePO | MarketingPO, version: int) -> Proposal:
        p = self.db.revise(self._to_case(rec), version)
        self._records[record_key(rec)] = rec
        return p

    def transfer(self, key: str, version: int, owner: str) -> Proposal:
        p = self.db.transfer(key, version, owner)
        self._records[key] = with_owner(self._records[key], owner)
        return p

    def finish(self, key: str, version: int) -> Proposal:
        p = self.db.finish(key, version)
        self._flow_for(p.case.kind).forget(key)
        self._packet_cache.pop(key, None)
        return p

    def draft(self, key: str) -> ApprovalPacket | None:
        proposal = self.db.get(key)
        flow = self._flow_for(proposal.case.kind)
        rendered = flow.draft(proposal)
        if rendered.value is None:
            self._packet_cache.pop(key, None)
            return None
        cache_key = (rendered.value, proposal.case.owner, proposal.verdict.rules)
        cached = self._packet_cache.get(key)
        if cached is not None and cached[:3] == cache_key:
            return cached[3]
        packet = self._assemble(proposal, proposal.verdict, rendered.value)
        self._packet_cache[key] = (*cache_key, packet)
        return packet

    def preview(
        self, rules: tuple[PolicyRule, ...], today: str | None = None
    ) -> tuple[Preview, dict[str, ApprovalPacket | None]]:
        plan = self.db.preview(to_reissue_rules(rules), today)
        rehearsed: dict[str, ApprovalPacket | None] = {}
        for change in plan.changes:
            proposal = self.db.get(change.key)
            flow = self._flow_for(proposal.case.kind)
            rendered = flow.preview(proposal, change)
            if rendered.value is None:
                rehearsed[change.key] = None
            else:
                rehearsed[change.key] = self._assemble(proposal, change.after, rendered.value)
        return plan, rehearsed

    def approve(
        self, rules: tuple[PolicyRule, ...], token: str, today: str | None = None, *, by: str
    ) -> Preview:
        return self.db.approve(to_reissue_rules(rules), token, today, by=by)

    def get(self, key: str) -> Proposal:
        return self.db.get(key)

    def pending(self) -> tuple[Proposal, ...]:
        return self.db.pending()

    def migrate_hardware_threshold(self, new_threshold_cents: int) -> int:
        """Workaround required for M4 because Reissue lacks numeric range predicates."""
        self.mid_threshold_cents = new_threshold_cents
        migrated = 0
        for p in self.db.pending():
            if p.case.kind == "hardware_po":
                rec = self._records[p.case.key]
                self.db.revise(self._to_case(rec), p.version)
                migrated += 1
        return migrated
