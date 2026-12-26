"""Independent full-replay oracle for two-team purchase approval.

Never imports reissue.Ledger, reissue.decide, or indexed_rival. Evaluates
policies directly on preexisting domain records by full scan so every
implementation can be checked for zero missed invalidations, zero missed
reviews, and exact packet output parity.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from itertools import groupby
from operator import attrgetter

from .preexisting_app import (
    ApprovalPacket,
    HardwarePO,
    MarketingPO,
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


@dataclass(frozen=True)
class RangePredicate:
    """Numeric range check on a raw integer field (for Maintenance Change M4)."""
    field: str
    min_inclusive: int | None = None
    max_exclusive: int | None = None

    def matches(self, value: int | None) -> bool | None:
        if value is None:
            return None
        if self.min_inclusive is not None and value < self.min_inclusive:
            return False
        if self.max_exclusive is not None and value >= self.max_exclusive:
            return False
        return True


@dataclass(frozen=True)
class PolicyRule:
    """Domain-neutral policy specification fed identically to oracle, Reissue, and rival."""
    key: str
    kind: str
    outcome: str
    when: dict[str, str] = field(default_factory=dict)
    ranges: tuple[RangePredicate, ...] = ()
    start: str = "0001-01-01"
    end: str = "9999-12-31"
    priority: int = 0
    since: str = "0001-01-01"
    until: str = "9999-12-31"

    def active(self, today: str) -> bool:
        return self.since <= today <= self.until


@dataclass(frozen=True)
class OracleVerdict:
    outcome: str
    reason: str
    rules: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()


@dataclass(frozen=True)
class OracleChange:
    key: str
    owner: str
    before: OracleVerdict
    after: OracleVerdict
    effect: str
    version: int


def record_key(rec: HardwarePO | MarketingPO) -> str:
    return rec.po_id if isinstance(rec, HardwarePO) else rec.request_id


def record_kind(rec: HardwarePO | MarketingPO) -> str:
    return "hardware_po" if isinstance(rec, HardwarePO) else "marketing_po"


def record_date(rec: HardwarePO | MarketingPO) -> str:
    return rec.requested_on if isinstance(rec, HardwarePO) else rec.submitted_on


def record_owner(rec: HardwarePO | MarketingPO) -> str:
    return rec.buyer if isinstance(rec, HardwarePO) else rec.coordinator


def with_owner(rec: HardwarePO | MarketingPO, owner: str) -> HardwarePO | MarketingPO:
    if isinstance(rec, HardwarePO):
        return replace(rec, buyer=owner)
    return replace(rec, coordinator=owner)


def _scalar_str(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, str)):
        return str(value)
    return None


def oracle_fields(
    rec: HardwarePO | MarketingPO,
    *,
    hw_mid_threshold_cents: int = 500_000,
) -> tuple[dict[str, str], dict[str, int]]:
    """Canonical domain observations (string facts + numeric fields) for the oracle."""
    facts: dict[str, str] = {}
    nums: dict[str, int] = {}
    if isinstance(rec, HardwarePO):
        nums["amount_cents"] = rec.amount_cents
        nums["tax_rate_bps"] = rec.tax_rate_bps
        raw = {
            "cost_center": rec.cost_center,
            "amount_cents": rec.amount_cents,
            "amount_band": hardware_amount_band(
                rec.amount_cents, mid_threshold_cents=hw_mid_threshold_cents
            ),
            "tax_rate_bps": rec.tax_rate_bps,
            "category": rec.category,
            "urgent": rec.urgent,
            "security_review": rec.security_review,
            "vendor.vendor_id": rec.vendor.vendor_id,
            "vendor.country": rec.vendor.country,
            "vendor.tier": rec.vendor.tier,
            "vendor.sanctions_checked": rec.vendor.sanctions_checked,
        }
    else:
        nums["spend_cents"] = rec.spend_cents
        raw = {
            "campaign_code": rec.campaign_code,
            "spend_cents": rec.spend_cents,
            "spend_band": marketing_spend_band(rec.spend_cents),
            "quarter": rec.quarter,
            "channel": rec.channel,
            "agency.agency_id": rec.agency.agency_id,
            "agency.region": rec.agency.region,
            "agency.msa_on_file": rec.agency.msa_on_file,
            "agency.uses_customer_data": rec.agency.uses_customer_data,
        }
    for k, v in raw.items():
        s = _scalar_str(v)
        if s is not None:
            facts[k] = s
    for k, v in rec.extra_attrs.items():
        s = _scalar_str(v)
        if s is not None:
            facts[f"extra_attrs.{k}"] = s
        if isinstance(v, int) and not isinstance(v, bool):
            nums[f"extra_attrs.{k}"] = v
    return facts, nums


def evaluate_record(
    rec: HardwarePO | MarketingPO,
    rules: tuple[PolicyRule, ...],
    today: str,
    *,
    hw_mid_threshold_cents: int = 500_000,
) -> OracleVerdict:
    """Independent priority-tier evaluator (never calls reissue.decide)."""
    kind = record_kind(rec)
    on = record_date(rec)
    facts, nums = oracle_fields(rec, hw_mid_threshold_cents=hw_mid_threshold_cents)
    active = [r for r in rules if r.kind == kind and r.active(today) and r.start <= on <= r.end]
    active.sort(key=attrgetter("priority"), reverse=True)

    evidence: list[str] = []
    unknown: set[str] = set()
    outcomes: set[str] = set()

    for _, tier in groupby(active, key=attrgetter("priority")):
        for rule in tier:
            falsified = False
            missing: list[str] = []
            for field_name, expected in rule.when.items():
                if field_name not in facts:
                    missing.append(field_name)
                elif facts[field_name] != expected:
                    falsified = True
                    break
            if falsified:
                continue
            for pred in rule.ranges:
                res = pred.matches(nums.get(pred.field))
                if res is False:
                    falsified = True
                    break
                if res is None:
                    missing.append(pred.field)
            if falsified:
                continue
            evidence.append(rule.key)
            if missing:
                unknown.update(missing)
            else:
                outcomes.add(rule.outcome)
        if outcomes:
            break

    keys = tuple(sorted(evidence))
    if unknown:
        return OracleVerdict("review", "missing facts", keys, tuple(sorted(unknown)))
    if not outcomes:
        return OracleVerdict("review", "no applicable rule")
    if len(outcomes) > 1:
        return OracleVerdict("review", "conflicting rules", keys)
    (outcome,) = outcomes
    return OracleVerdict(outcome, "manual rule" if outcome == "review" else "matched", keys)


def render_oracle_packet(
    rec: HardwarePO | MarketingPO,
    verdict: OracleVerdict,
    *,
    code_version: int = 1,
) -> ApprovalPacket | None:
    """Authoritative from-scratch packet rendering for verifying step reuse correctness."""
    if verdict.outcome == "review":
        return None
    if isinstance(rec, HardwarePO):
        quote = compute_quote(rec.line_items, rec.tax_rate_bps)
        if code_version == 1:
            comp = assess_vendor_compliance(rec.vendor, rec.category, rec.security_review)
            return build_hardware_packet(
                rec.po_id, rec.requested_on, rec.buyer, rec.cost_center,
                quote, comp, verdict.outcome, verdict.rules,
            )
        comp = assess_vendor_compliance_v2(rec.vendor, rec.category, rec.security_review)
        return build_hardware_packet_v2(
            rec.po_id, rec.requested_on, rec.buyer, rec.cost_center, rec.urgent,
            quote, comp, verdict.outcome, verdict.rules,
        )
    budget = compute_campaign_budget(rec.deliverables, rec.quarter)
    legal = check_legal_readiness(rec.agency, rec.channel)
    if code_version == 1:
        return build_marketing_brief(
            rec.request_id, rec.submitted_on, rec.coordinator, rec.campaign_code,
            budget, legal, verdict.outcome, verdict.rules,
        )
    return build_marketing_brief_v2(
        rec.request_id, rec.submitted_on, rec.coordinator, rec.campaign_code, rec.agency.region,
        budget, legal, verdict.outcome, verdict.rules,
    )


class FullReplayOracle:
    """Full-replay reference state machine for checking all pending/closed work."""

    def __init__(self, *, hw_mid_threshold_cents: int = 500_000):
        self.hw_mid_threshold_cents = hw_mid_threshold_cents
        self.records: dict[str, HardwarePO | MarketingPO] = {}
        self.verdicts: dict[str, OracleVerdict] = {}
        self.versions: dict[str, int] = {}
        self.closed: set[str] = set()
        self.rules: tuple[PolicyRule, ...] = ()
        self.today: str = ""
        self.epoch: int = 0
        self.revision: int = 0
        self.code_version: int = 1

    def load(self, records, rules: tuple[PolicyRule, ...], today: str) -> None:
        self.rules = tuple(sorted(rules, key=attrgetter("key")))
        self.today = today
        self.epoch = 1
        self.revision = 1
        for rec in records:
            k = record_key(rec)
            self.records[k] = rec
            self.verdicts[k] = evaluate_record(
                rec, self.rules, today, hw_mid_threshold_cents=self.hw_mid_threshold_cents
            )
            self.versions[k] = 1

    def add(self, rec: HardwarePO | MarketingPO) -> None:
        k = record_key(rec)
        self.epoch += 1
        self.records[k] = rec
        self.verdicts[k] = evaluate_record(
            rec, self.rules, self.today, hw_mid_threshold_cents=self.hw_mid_threshold_cents
        )
        self.versions[k] = self.epoch

    def revise(self, rec: HardwarePO | MarketingPO) -> None:
        k = record_key(rec)
        assert k not in self.closed
        self.epoch += 1
        self.records[k] = rec
        self.verdicts[k] = evaluate_record(
            rec, self.rules, self.today, hw_mid_threshold_cents=self.hw_mid_threshold_cents
        )
        self.versions[k] = self.epoch

    def transfer(self, key: str, owner: str) -> None:
        assert key not in self.closed
        self.epoch += 1
        self.records[key] = with_owner(self.records[key], owner)
        self.verdicts[key] = evaluate_record(
            self.records[key], self.rules, self.today,
            hw_mid_threshold_cents=self.hw_mid_threshold_cents,
        )
        self.versions[key] = self.epoch

    def finish(self, key: str) -> None:
        assert key not in self.closed
        assert self.verdicts[key].outcome != "review"
        self.epoch += 1
        self.closed.add(key)
        self.versions[key] = self.epoch

    def preview(self, rules: tuple[PolicyRule, ...], today: str | None = None) -> tuple[OracleChange, ...]:
        target_day = self.today if today is None else today
        ordered = tuple(sorted(rules, key=attrgetter("key")))
        changes: list[OracleChange] = []
        for k in sorted(self.records):
            if k in self.closed:
                continue
            before = self.verdicts[k]
            after = evaluate_record(
                self.records[k], ordered, target_day,
                hw_mid_threshold_cents=self.hw_mid_threshold_cents,
            )
            if before == after:
                continue
            if after.outcome == before.outcome:
                effect = "evidence"
            else:
                effect = "review" if after.outcome == "review" else "repair"
            changes.append(OracleChange(k, record_owner(self.records[k]), before, after, effect, self.versions[k]))
        return tuple(changes)

    def approve(self, rules: tuple[PolicyRule, ...], today: str | None = None) -> tuple[OracleChange, ...]:
        target_day = self.today if today is None else today
        changes = self.preview(rules, target_day)
        ordered = tuple(sorted(rules, key=attrgetter("key")))
        if target_day == self.today and ordered == self.rules:
            return changes
        self.revision += 1
        self.epoch += 1
        self.today = target_day
        self.rules = ordered
        for c in changes:
            self.verdicts[c.key] = c.after
            self.versions[c.key] = self.epoch
        return changes

    def expected_packet(self, key: str) -> ApprovalPacket | None:
        return render_oracle_packet(self.records[key], self.verdicts[key], code_version=self.code_version)
