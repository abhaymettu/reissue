"""Independent full-replay oracle for the matched-threshold comparison.

Never imports reissue.Ledger, reissue.decide, or matched_rival. Evaluates
policies from scratch on every cutover to check zero missed or false changes.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from itertools import groupby
from operator import attrgetter

from reissue import Range

from experiments.portability.preexisting_app import (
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
)


@dataclass(frozen=True)
class SpecRule:
    """Neutral rule specification translated identically to Reissue and MatchedRival."""
    key: str
    kind: str
    outcome: str
    when: dict[str, str | Range]
    start: str = "0001-01-01"
    end: str = "9999-12-31"
    priority: int = 0
    since: str = "0001-01-01"
    until: str = "9999-12-31"

    def active(self, today: str) -> bool:
        return self.since <= today <= self.until


@dataclass(frozen=True)
class RefVerdict:
    outcome: str
    reason: str
    rules: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()


def eval_facts(
    kind: str,
    on: str,
    facts: dict[str, str | int],
    rules: tuple[SpecRule, ...],
    today: str,
) -> RefVerdict:
    """Independent full-scan tier evaluator."""
    active = [r for r in rules if r.kind == kind and r.active(today) and r.start <= on <= r.end]
    active.sort(key=attrgetter("priority"), reverse=True)
    evidence: list[str] = []
    unknown: set[str] = set()
    outcomes: set[str] = set()
    for _, tier in groupby(active, key=attrgetter("priority")):
        for rule in tier:
            falsified = False
            missing: list[str] = []
            for k, cond in rule.when.items():
                if k not in facts:
                    missing.append(k)
                    continue
                val = facts[k]
                if isinstance(cond, Range):
                    if type(val) is not int:
                        missing.append(k)
                    elif not cond.contains(val):
                        falsified = True
                        break
                else:
                    if type(val) is not str:
                        missing.append(k)
                    elif val != cond:
                        falsified = True
                        break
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
        return RefVerdict("review", "missing facts", keys, tuple(sorted(unknown)))
    if not outcomes:
        return RefVerdict("review", "no applicable rule")
    if len(outcomes) > 1:
        return RefVerdict("review", "conflicting rules", keys)
    (outcome,) = outcomes
    return RefVerdict(outcome, "manual rule" if outcome == "review" else "matched", keys)


def record_facts_oracle(rec: HardwarePO | MarketingPO) -> dict[str, str | int]:
    facts: dict[str, str | int] = {}
    if isinstance(rec, HardwarePO):
        raw = {
            "cost_center": rec.cost_center,
            "amount_cents": rec.amount_cents,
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
        raw = {
            "campaign_code": rec.campaign_code,
            "spend_cents": rec.spend_cents,
            "quarter": rec.quarter,
            "channel": rec.channel,
            "agency.agency_id": rec.agency.agency_id,
            "agency.region": rec.agency.region,
            "agency.msa_on_file": rec.agency.msa_on_file,
            "agency.uses_customer_data": rec.agency.uses_customer_data,
        }
    for k, v in raw.items():
        if v is None:
            continue
        if isinstance(v, bool):
            facts[k] = "true" if v else "false"
        elif type(v) is int:
            facts[k] = v
        elif isinstance(v, str) and v.strip():
            facts[k] = v
    for k, v in rec.extra_attrs.items():
        if v is None:
            continue
        if isinstance(v, bool):
            facts[f"extra_attrs.{k}"] = "true" if v else "false"
        elif type(v) is int:
            facts[f"extra_attrs.{k}"] = v
        elif isinstance(v, str) and v.strip():
            facts[f"extra_attrs.{k}"] = v
    return facts


def render_ref_packet(rec: HardwarePO | MarketingPO, verdict: RefVerdict, *, code_version: int = 1) -> ApprovalPacket | None:
    if verdict.outcome == "review":
        return None
    if isinstance(rec, HardwarePO):
        q = compute_quote(rec.line_items, rec.tax_rate_bps)
        if code_version == 1:
            comp = assess_vendor_compliance(rec.vendor, rec.category, rec.security_review)
            return build_hardware_packet(
                rec.po_id, rec.requested_on, rec.buyer, rec.cost_center,
                q, comp, verdict.outcome, verdict.rules,
            )
        comp = assess_vendor_compliance_v2(rec.vendor, rec.category, rec.security_review)
        return build_hardware_packet_v2(
            rec.po_id, rec.requested_on, rec.buyer, rec.cost_center, rec.urgent,
            q, comp, verdict.outcome, verdict.rules,
        )
    b = compute_campaign_budget(rec.deliverables, rec.quarter)
    leg = check_legal_readiness(rec.agency, rec.channel)
    if code_version == 1:
        return build_marketing_brief(
            rec.request_id, rec.submitted_on, rec.coordinator, rec.campaign_code,
            b, leg, verdict.outcome, verdict.rules,
        )
    return build_marketing_brief_v2(
        rec.request_id, rec.submitted_on, rec.coordinator, rec.campaign_code, rec.agency.region,
        b, leg, verdict.outcome, verdict.rules,
    )


class IndependentOracle:
    """Full-replay reference state machine for verifying parity across all systems."""

    def __init__(self):
        self.records: dict[str, HardwarePO | MarketingPO] = {}
        self.verdicts: dict[str, RefVerdict] = {}
        self.closed: set[str] = set()
        self.rules: tuple[SpecRule, ...] = ()
        self.today: str = ""
        self.code_version: int = 1

    def _key(self, rec):
        return rec.po_id if isinstance(rec, HardwarePO) else rec.request_id

    def _kind(self, rec):
        return "hardware_po" if isinstance(rec, HardwarePO) else "marketing_po"

    def _date(self, rec):
        return rec.requested_on if isinstance(rec, HardwarePO) else rec.submitted_on

    def _eval(self, rec, rules, today):
        return eval_facts(self._kind(rec), self._date(rec), record_facts_oracle(rec), rules, today)

    def load(self, records, rules: tuple[SpecRule, ...], today: str) -> None:
        self.rules = tuple(sorted(rules, key=attrgetter("key")))
        self.today = today
        for rec in records:
            k = self._key(rec)
            self.records[k] = rec
            self.verdicts[k] = self._eval(rec, self.rules, today)

    def revise(self, rec) -> None:
        k = self._key(rec)
        assert k not in self.closed
        self.records[k] = rec
        self.verdicts[k] = self._eval(rec, self.rules, self.today)

    def transfer(self, key: str, owner: str) -> None:
        assert key not in self.closed
        rec = self.records[key]
        self.records[key] = replace(rec, buyer=owner) if isinstance(rec, HardwarePO) else replace(rec, coordinator=owner)
        self.verdicts[key] = self._eval(self.records[key], self.rules, self.today)

    def finish(self, key: str) -> None:
        assert key not in self.closed and self.verdicts[key].outcome != "review"
        self.closed.add(key)

    def approve(self, rules: tuple[SpecRule, ...], today: str | None = None) -> dict[str, RefVerdict]:
        target = self.today if today is None else today
        ordered = tuple(sorted(rules, key=attrgetter("key")))
        changed: dict[str, RefVerdict] = {}
        for k, rec in sorted(self.records.items()):
            if k in self.closed:
                continue
            after = self._eval(rec, ordered, target)
            if after != self.verdicts[k]:
                changed[k] = after
                self.verdicts[k] = after
        self.rules = ordered
        self.today = target
        return changed

    def expected_packet(self, key: str) -> ApprovalPacket | None:
        return render_ref_packet(self.records[key], self.verdicts[key], code_version=self.code_version)
