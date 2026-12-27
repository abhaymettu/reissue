"""Heterogeneous 3-team benchmark: Purchase Approvals + Shipment Manifests + Support Refunds.

Measures both multi-team onboarding/maintenance cost (marginal cost of Teams 1, 2, 3)
and paired wall/CPU performance across:
- Startup (1,200 heterogeneous records across 3 teams on one on-disk SQLite DB)
- Live per-team edits (verifying granular step reuse + zero stale drafts)
- Atomic cross-team policy cutover (threshold shift + customs hold + storm waiver in one txn)
- Code revisions adding conditional reads across teams
- Persisted on-disk restart + stale-version rejection

Both `reissue_auto` and `rival_indexed_clean` share identical SQLite durability,
range-diff + missing-fact candidate selection, and lightweight metadata fetches
(zero asymmetric SQL shortcuts).
"""

from __future__ import annotations

import argparse
import enum
import json
import tempfile
import tokenize
from dataclasses import dataclass, field, replace
from io import StringIO
from pathlib import Path
from statistics import median, quantiles
from time import perf_counter_ns, process_time_ns
from typing import Any

from reissue import Adapter, Case, Ledger, Range, Rule, Stale, Verdict, decide, facts_from

from experiments.draft_reuse.manifest_app import (
    ShipmentManifest,
    ShipmentOrder,
    StepMeter,
    build_customs_v1,
    build_customs_v2,
    build_packing_plan_v1,
    make_shipment_workload,
    render_manifest_v1,
    render_manifest_v2,
)

DAY = "2027-03-01"


# ---------------------------------------------------------------------------
# Team 1: Purchase Approvals (StrEnum + int64 Range threshold + nested Vendor)
# ---------------------------------------------------------------------------


class Department(enum.StrEnum):
    INFRA = "infra"
    SECURITY = "security"
    MARKETING = "marketing"


class Currency(enum.StrEnum):
    USD = "USD"
    EUR = "EUR"


@dataclass(frozen=True)
class Vendor:
    name: str
    country: str
    approved: bool = True
    risk_tier: str = "low"


@dataclass(frozen=True)
class PurchaseRequest:
    req_id: str
    created_on: str
    approver: str
    department: Department
    currency: Currency
    amount_cents: int
    vendor: Vendor
    cost_center: str
    line_items: tuple[tuple[str, int, int], ...]  # (sku, qty, unit_cents)
    notes: dict[str, str] = field(default_factory=dict)


def calc_purchase_budget_v1(rec: Any, *, meter: StepMeter | None = None) -> dict[str, int | str]:
    if meter is not None:
        meter.record("purchase.budget")
    subtotal = sum(qty * unit for _sku, qty, unit in rec.line_items)
    fx_bps = 10_000 if rec.currency == "USD" else 10_850
    usd_cents = (subtotal * fx_bps + 5_000) // 10_000
    buffer_pct = 8 if rec.vendor.risk_tier == "high" else 3
    reserve_cents = (usd_cents * buffer_pct) // 100
    return {
        "subtotal": subtotal,
        "usd_cents": usd_cents,
        "reserve_cents": reserve_cents,
        "total_usd_cents": usd_cents + reserve_cents,
    }


def build_purchase_packet_v1(rec: Any, budget: dict, outcome: str, rules: tuple[str, ...], *, meter: StepMeter | None = None) -> str:
    if meter is not None:
        meter.record("purchase.packet")
    extra = f" | cfo_code={rec.notes.get('cfo_code', 'PENDING')}" if outcome == "cfo_approval" else ""
    return (
        f"PO {rec.req_id} [{outcome}] dept={rec.department} vendor={rec.vendor.name}({rec.vendor.country}) "
        f"usd={budget['total_usd_cents']} cc={rec.cost_center} rules={','.join(rules)}{extra}"
    )


def build_purchase_packet_v2(rec: Any, budget: dict, outcome: str, rules: tuple[str, ...], *, meter: StepMeter | None = None) -> str:
    if meter is not None:
        meter.record("purchase.packet")
    extra = ""
    if outcome == "cfo_approval":
        extra = f" | cfo_code={rec.notes.get('cfo_code', 'PENDING')} risk={rec.vendor.risk_tier}"
    elif rec.department == "security":
        extra = f" | sec_ticket={rec.notes.get('sec_ticket', 'UNLINKED')}"
    return (
        f"PO {rec.req_id} [{outcome}] dept={rec.department} vendor={rec.vendor.name}({rec.vendor.country}) "
        f"usd={budget['total_usd_cents']} cc={rec.cost_center} rules={','.join(rules)}{extra}"
    )


# ---------------------------------------------------------------------------
# Team 3: Support Refunds (Itinerary + fare balance + waiver routing)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Itinerary:
    origin: str
    destination: str
    flight_no: str
    cabin: str = "economy"


@dataclass(frozen=True)
class RefundTicket:
    ticket_id: str
    flight_day: str
    agent: str
    loyalty_tier: str
    fare_cents: int
    used_cents: int
    tax_cents: int
    itinerary: Itinerary
    channel: str = "web"


def calc_refund_balance(rec: Any, *, meter: StepMeter | None = None) -> dict[str, int]:
    if meter is not None:
        meter.record("refund.balance")
    unused = max(0, rec.fare_cents - rec.used_cents)
    prorated_tax = (rec.tax_cents * unused) // max(1, rec.fare_cents)
    fee = 0 if rec.loyalty_tier in ("gold", "platinum") else min(2_500, unused // 10)
    return {
        "unused": unused,
        "tax": prorated_tax,
        "fee": fee,
        "refundable_cents": max(0, unused + prorated_tax - fee),
    }


def render_refund_reply(rec: Any, bal: dict, outcome: str, rules: tuple[str, ...], *, meter: StepMeter | None = None) -> str:
    if meter is not None:
        meter.record("refund.reply")
    amt = bal["refundable_cents"] + (bal["fee"] if outcome == "waiver_refund" else 0)
    dest = "original payment method" if outcome in ("refund", "waiver_refund") else "travel credit"
    return (
        f"TICKET {rec.ticket_id} ({rec.itinerary.origin}->{rec.itinerary.destination} {rec.itinerary.flight_no}) "
        f"[{outcome}] ${amt / 100:.2f} to {dest} via {rec.channel} ({','.join(rules)})"
    )


# ---------------------------------------------------------------------------
# Synthetic 3-team workload & cross-team policy rules
# ---------------------------------------------------------------------------


def make_heterogeneous_workload(per_team: int = 400) -> tuple[list[PurchaseRequest], list[ShipmentOrder], list[RefundTicket]]:
    depts = (Department.INFRA, Department.SECURITY, Department.MARKETING)
    currencies = (Currency.USD, Currency.EUR)
    purchases: list[PurchaseRequest] = []
    for i in range(per_team):
        dept = depts[i % 3]
        cur = currencies[i % 2]
        amt = 120_000 + (i * 37_000) % 900_000
        risk = "high" if i % 5 == 0 else "low"
        country = "DE" if i % 4 == 0 else "US"
        items = tuple((f"SKU-{i}-{j}", (j % 3) + 1, amt // 6) for j in range(3 + (i % 4)))
        notes = {}
        if i % 3 == 0:
            notes["cfo_code"] = f"CFO-{i:04d}"
        if dept == Department.SECURITY and i % 2 == 0:
            notes["sec_ticket"] = f"SEC-{i:04d}"
        purchases.append(
            PurchaseRequest(
                req_id=f"PO-{i:04d}",
                created_on=DAY,
                approver=f"buyer-{i % 4}",
                department=dept,
                currency=cur,
                amount_cents=amt,
                vendor=Vendor(name=f"Vendor-{i % 20}", country=country, approved=(i % 11 != 0), risk_tier=risk),
                cost_center=f"CC-{100 + (i % 8)}",
                line_items=items,
                notes=notes,
            )
        )

    shipments = make_shipment_workload(per_team, international_ratio=0.5)

    origins = ("ORD", "JFK", "SFO", "LAX", "BOS", "DEN")
    tiers = ("bronze", "silver", "gold", "platinum")
    refunds: list[RefundTicket] = []
    for i in range(per_team):
        fare = 28_000 + (i * 4_300) % 95_000
        used = (fare // 3) if i % 4 == 0 else 0
        refunds.append(
            RefundTicket(
                ticket_id=f"TKT-{i:04d}",
                flight_day=DAY,
                agent=f"desk-{i % 5}",
                loyalty_tier=tiers[i % 4],
                fare_cents=fare,
                used_cents=used,
                tax_cents=fare // 12,
                itinerary=Itinerary(
                    origin=origins[i % len(origins)],
                    destination=origins[(i + 2) % len(origins)],
                    flight_no=f"UA{100 + (i % 800)}",
                    cabin="business" if i % 6 == 0 else "economy",
                ),
                channel="mobile" if i % 3 == 0 else "web",
            )
        )
    return purchases, shipments, refunds


RULES_V1: tuple[Rule, ...] = (
    # Team 1: purchase
    Rule("po-base", "purchase", "manager_approval"),
    Rule("po-cfo", "purchase", "cfo_approval", {"amount_cents": Range(low=500_000)}, priority=10),
    Rule("po-unapproved", "purchase", "vendor_review", {"vendor.approved": "false"}, priority=20),
    # Team 2: shipment
    Rule("sh-dom", "shipment", "standard_ground", {"destination.country": "US"}),
    Rule("sh-air", "shipment", "priority_air", {"declared_value_cents": Range.below(500_000)}, priority=1),
    Rule("sh-exp", "shipment", "insured_express", {"declared_value_cents": Range(low=500_000)}, priority=1),
    Rule("sh-dom-def", "shipment", "standard_ground", {"destination.country": "US", "declared_value_cents": Range.below(500_000)}, priority=2),
    # Team 3: refund
    Rule("rf-base", "refund", "credit"),
    Rule("rf-plat", "refund", "refund", {"loyalty_tier": "platinum"}, priority=5),
)

# Simultaneous cross-team policy cutover:
# 1) purchase CFO threshold drops 500k -> 380k
# 2) shipment insured_express threshold drops 500k -> 350k + DE customs hold >= 600k
# 3) refund storm waiver added for origin=ORD
RULES_V2: tuple[Rule, ...] = (
    Rule("po-base", "purchase", "manager_approval"),
    Rule("po-cfo", "purchase", "cfo_approval", {"amount_cents": Range(low=380_000)}, priority=10),
    Rule("po-unapproved", "purchase", "vendor_review", {"vendor.approved": "false"}, priority=20),
    Rule("sh-dom", "shipment", "standard_ground", {"destination.country": "US"}),
    Rule("sh-air", "shipment", "priority_air", {"declared_value_cents": Range.below(350_000)}, priority=1),
    Rule("sh-exp", "shipment", "insured_express", {"declared_value_cents": Range(low=350_000)}, priority=1),
    Rule("sh-dom-def", "shipment", "standard_ground", {"destination.country": "US", "declared_value_cents": Range.below(350_000)}, priority=2),
    Rule("sh-de-hold", "shipment", "customs_hold", {"destination.country": "DE", "declared_value_cents": Range(low=600_000)}, priority=10),
    Rule("rf-base", "refund", "credit"),
    Rule("rf-plat", "refund", "refund", {"loyalty_tier": "platinum"}, priority=5),
    Rule("rf-ord-storm", "refund", "waiver_refund", {"itinerary.origin": "ORD"}, start=DAY, end=DAY, priority=15),
)


# ---------------------------------------------------------------------------
# Independent Fresh Oracle
# ---------------------------------------------------------------------------


def fresh_eval_any(rec: Any, rules: tuple[Rule, ...], today: str, *, code_version: int) -> tuple[Verdict, Any]:
    if isinstance(rec, PurchaseRequest):
        facts = facts_from(rec, exclude=frozenset({"req_id", "created_on", "approver"}))
        verdict = decide(Case(rec.req_id, "purchase", rec.created_on, facts, rec.approver), rules, today)
        if verdict.outcome == "review":
            return verdict, None
        budget = calc_purchase_budget_v1(rec)
        pkt = build_purchase_packet_v1(rec, budget, verdict.outcome, verdict.rules) if code_version == 1 else build_purchase_packet_v2(rec, budget, verdict.outcome, verdict.rules)
        return verdict, pkt
    if isinstance(rec, ShipmentOrder):
        facts = facts_from(rec, exclude=frozenset({"order_id", "ship_date", "dispatcher"}))
        verdict = decide(Case(rec.order_id, "shipment", rec.ship_date, facts, rec.dispatcher), rules, today)
        if verdict.outcome == "review":
            return verdict, None
        packing = build_packing_plan_v1(rec)
        if code_version == 1:
            customs = build_customs_v1(rec)
            return verdict, render_manifest_v1(rec, packing, customs, verdict.outcome, verdict.rules)
        customs = build_customs_v2(rec)
        return verdict, render_manifest_v2(rec, packing, customs, verdict.outcome, verdict.rules)
    if isinstance(rec, RefundTicket):
        facts = facts_from(rec, exclude=frozenset({"ticket_id", "flight_day", "agent"}))
        verdict = decide(Case(rec.ticket_id, "refund", rec.flight_day, facts, rec.agent), rules, today)
        if verdict.outcome == "review":
            return verdict, None
        bal = calc_refund_balance(rec)
        return verdict, render_refund_reply(rec, bal, verdict.outcome, verdict.rules)
    raise TypeError(type(rec))


# --- CLIENT CODE: REISSUE AUTO (3 TEAMS VIA Adapter.bind) ---


def bind_all_teams_reissue(app: Adapter, meter: StepMeter) -> None:
    app.bind(
        "purchase", PurchaseRequest, key="req_id", on="created_on", owner="approver",
        steps={
            "budget": lambda ctx: calc_purchase_budget_v1(ctx.record, meter=meter),
            "packet": lambda ctx: build_purchase_packet_v1(ctx.record, ctx.step("budget"), ctx.outcome, ctx.rules, meter=meter),
        },
    ).bind(
        "shipment", ShipmentOrder, key="order_id", on="ship_date", owner="dispatcher",
        steps={
            "packing": lambda ctx: build_packing_plan_v1(ctx.record, meter=meter),
            "customs": lambda ctx: build_customs_v1(ctx.record, meter=meter),
            "manifest": lambda ctx: render_manifest_v1(ctx.record, ctx.step("packing"), ctx.step("customs"), ctx.outcome, ctx.rules, meter=meter),
        },
    ).bind(
        "refund", RefundTicket, key="ticket_id", on="flight_day", owner="agent",
        steps={
            "balance": lambda ctx: calc_refund_balance(ctx.record, meter=meter),
            "reply": lambda ctx: render_refund_reply(ctx.record, ctx.step("balance"), ctx.outcome, ctx.rules, meter=meter),
        },
    )


def upgrade_v2_reissue(app: Adapter, meter: StepMeter) -> None:
    app.replace_steps("purchase", {
        "packet": lambda ctx: build_purchase_packet_v2(ctx.record, ctx.step("budget"), ctx.outcome, ctx.rules, meter=meter),
    })
    app.replace_steps("shipment", {
        "customs": lambda ctx: build_customs_v2(ctx.record, meter=meter),
        "manifest": lambda ctx: render_manifest_v2(ctx.record, ctx.step("packing"), ctx.step("customs"), ctx.outcome, ctx.rules, meter=meter),
    })


# --- SHARED INFRASTRUCTURE: RIVAL MULTI-TEAM LEDGER RUNNER ---


class _RivalMultiTeamBase:
    """Matched SQLite Ledger runner with identical metadata queries & durability."""

    def __init__(self, db_path: str = ":memory:"):
        self.db = Ledger(db_path)
        self.meter = StepMeter()
        self.code_version = 1
        self._records: dict[str, Any] = {}
        self._caches: dict[str, dict[str, tuple[Any, Any]]] = {}

    def close(self) -> None:
        self.db.close()

    def _rec_key(self, rec: Any) -> str:
        if isinstance(rec, PurchaseRequest):
            return rec.req_id
        if isinstance(rec, ShipmentOrder):
            return rec.order_id
        if isinstance(rec, RefundTicket):
            return rec.ticket_id
        raise TypeError(type(rec))

    def _to_case(self, rec: Any) -> Case:
        raise NotImplementedError

    def _render(self, rec: Any, verdict: Verdict, cache: dict, *, remember: bool) -> Any:
        raise NotImplementedError

    def attach(self, records) -> None:
        for r in records:
            self._records[self._rec_key(r)] = r

    def load(self, records, rules: tuple[Rule, ...], today: str) -> None:
        cases = []
        for r in records:
            self._records[self._rec_key(r)] = r
            cases.append(self._to_case(r))
        self.db.load(cases, rules, today)

    def revise(self, rec: Any, version: int):
        p = self.db.revise(self._to_case(rec), version)
        self._records[self._rec_key(rec)] = rec
        return p

    def finish(self, key: str, version: int):
        p = self.db.finish(key, version)
        self._caches.pop(key, None)
        return p

    def get(self, key: str):
        return self.db.get(key)

    def draft(self, key: str) -> Any:
        _k, _kind, _day, _owner, _ver, verdict, closed, _facts, _iver = self.db._proposal_meta(key)
        if closed:
            raise Stale("cannot draft a completed action")
        cache = self._caches.setdefault(key, {})
        return self._render(self._records[key], verdict, cache, remember=True)

    def preview(self, rules: tuple[Rule, ...], today: str | None = None):
        plan = self.db.preview(rules, today)
        if not plan.changes:
            return plan, {}
        meta_by_key = self.db._proposal_meta_many(c.key for c in plan.changes)
        rehearsed: dict[str, Any] = {}
        for c in plan.changes:
            row = meta_by_key.get(c.key)
            if row is None or row[3] != c.owner or row[4] != c.version or row[5] != c.before or row[6]:
                raise Stale("change and draft refer to different proposals")
            rehearsed[c.key] = self._render(self._records[c.key], c.after, dict(self._caches.get(c.key, {})), remember=False)
        return plan, rehearsed

    def approve(self, rules: tuple[Rule, ...], token: str, today: str | None = None, *, by: str):
        return self.db.approve(rules, token, today, by=by)


# --- CLIENT CODE: RIVAL CASE EXTRACTORS (3 TEAMS) ---


def _rival_case_extractor(rec: Any) -> Case:
    if isinstance(rec, PurchaseRequest):
        facts: dict[str, str | int] = {
            "department": rec.department,
            "currency": rec.currency,
            "amount_cents": rec.amount_cents,
            "vendor.name": rec.vendor.name,
            "vendor.country": rec.vendor.country,
            "vendor.approved": "true" if rec.vendor.approved else "false",
            "vendor.risk_tier": rec.vendor.risk_tier,
            "cost_center": rec.cost_center,
        }
        for k, v in rec.notes.items():
            if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip():
                facts[f"notes.{k}"] = v
        return Case(rec.req_id, "purchase", rec.created_on, facts, rec.approver)
    if isinstance(rec, ShipmentOrder):
        dest, car = rec.destination, rec.carrier
        facts = {
            "declared_value_cents": rec.declared_value_cents,
            "customer_tier": rec.customer_tier,
            "destination.country": dest.country,
            "destination.postal_code": dest.postal_code,
            "destination.commercial": "true" if dest.commercial else "false",
            "carrier.code": car.code,
            "carrier.service_level": car.service_level,
            "carrier.priority_lane": "true" if car.priority_lane else "false",
        }
        if dest.region is not None:
            facts["destination.region"] = dest.region
        if dest.remote_area is not None:
            facts["destination.remote_area"] = "true" if dest.remote_area else "false"
        if car.hazmat_certified is not None:
            facts["carrier.hazmat_certified"] = "true" if car.hazmat_certified else "false"
        if rec.insurance_cents is not None:
            facts["insurance_cents"] = rec.insurance_cents
        if rec.customs_broker is not None:
            facts["customs_broker"] = rec.customs_broker
        for k, v in rec.extra_attrs.items():
            if isinstance(v, bool):
                facts[f"extra_attrs.{k}"] = "true" if v else "false"
            elif type(v) is int:
                facts[f"extra_attrs.{k}"] = v
            elif isinstance(v, str) and v.strip():
                facts[f"extra_attrs.{k}"] = v
        return Case(rec.order_id, "shipment", rec.ship_date, facts, rec.dispatcher)
    if isinstance(rec, RefundTicket):
        it = rec.itinerary
        facts = {
            "loyalty_tier": rec.loyalty_tier,
            "fare_cents": rec.fare_cents,
            "used_cents": rec.used_cents,
            "tax_cents": rec.tax_cents,
            "itinerary.origin": it.origin,
            "itinerary.destination": it.destination,
            "itinerary.flight_no": it.flight_no,
            "itinerary.cabin": it.cabin,
            "channel": rec.channel,
        }
        return Case(rec.ticket_id, "refund", rec.flight_day, facts, rec.agent)
    raise TypeError(type(rec))


# --- CLIENT CODE: RIVAL EXPLICIT-DEP INDEXED WORKFLOW (3 TEAMS) ---


class RivalIndexedClean(_RivalMultiTeamBase):
    """Correctly maintained explicit-dependency rival across all 3 heterogeneous teams."""

    def upgrade_v2(self) -> None:
        self.code_version = 2

    def _to_case(self, rec: Any) -> Case:
        return _rival_case_extractor(rec)

    def _render(self, rec: Any, verdict: Verdict, cache: dict, *, remember: bool) -> Any:
        if verdict.outcome == "review":
            if remember:
                cache.clear()
            return None
        if isinstance(rec, PurchaseRequest):
            bk = (rec.line_items, rec.currency, rec.vendor.risk_tier)
            hit = cache.get("budget")
            if hit is not None and hit[0] == bk:
                budget = hit[1]
            else:
                budget = calc_purchase_budget_v1(rec, meter=self.meter)
                if remember:
                    cache["budget"] = (bk, budget)
            if self.code_version == 1:
                cfo = rec.notes.get("cfo_code") if verdict.outcome == "cfo_approval" else None
                pk = (1, rec.req_id, verdict.outcome, verdict.rules, rec.department, rec.vendor.name, rec.vendor.country, rec.cost_center, budget["total_usd_cents"], cfo)
            else:
                cfo = (rec.notes.get("cfo_code"), rec.vendor.risk_tier) if verdict.outcome == "cfo_approval" else None
                sec = rec.notes.get("sec_ticket") if (verdict.outcome != "cfo_approval" and rec.department == "security") else None
                pk = (2, rec.req_id, verdict.outcome, verdict.rules, rec.department, rec.vendor.name, rec.vendor.country, rec.cost_center, budget["total_usd_cents"], cfo, sec)
            hit = cache.get("packet")
            if hit is not None and hit[0] == pk:
                return hit[1]
            pkt = build_purchase_packet_v1(rec, budget, verdict.outcome, verdict.rules, meter=self.meter) if self.code_version == 1 else build_purchase_packet_v2(rec, budget, verdict.outcome, verdict.rules, meter=self.meter)
            if remember:
                cache["packet"] = (pk, pkt)
            return pkt

        if isinstance(rec, ShipmentOrder):
            pk = (1, rec.packages, rec.carrier.service_level)
            hit = cache.get("packing")
            if hit is not None and hit[0] == pk:
                packing = hit[1]
            else:
                packing = build_packing_plan_v1(rec, meter=self.meter)
                if remember:
                    cache["packing"] = (pk, packing)
            country = rec.destination.country
            has_haz = any(p.hazmat_class is not None for p in rec.packages)
            haz_cert = rec.carrier.hazmat_certified if has_haz else None
            if country == "US":
                ck = (1, "US", rec.packages, haz_cert)
            elif self.code_version == 1:
                ck = (1, country, rec.packages, rec.customs_broker, haz_cert)
            else:
                reg = rec.destination.region if country in ("DE", "FR", "GB") else None
                has_dual = any((p.hs_code or "") in ("8542", "9013") for p in rec.packages)
                lic = rec.extra_attrs.get("export_license") if has_dual else None
                ck = (2, country, reg, rec.packages, rec.customs_broker, haz_cert, lic)
            hit = cache.get("customs")
            if hit is not None and hit[0] == ck:
                customs = hit[1]
            else:
                customs = build_customs_v1(rec, meter=self.meter) if self.code_version == 1 else build_customs_v2(rec, meter=self.meter)
                if remember:
                    cache["customs"] = (ck, customs)
            cond = rec.insurance_cents if verdict.outcome == "insured_express" else (rec.destination.remote_area if verdict.outcome == "standard_ground" else None)
            base_mk = (self.code_version, rec.order_id, rec.ship_date, rec.dispatcher, rec.carrier.code, country, rec.destination.postal_code, verdict.outcome, verdict.rules, cond, packing, customs)
            if self.code_version == 1:
                mk = base_mk
            else:
                tier = rec.customer_tier if verdict.outcome in ("priority_air", "insured_express") else None
                mk = (*base_mk, tier, rec.carrier.priority_lane)
            hit = cache.get("manifest")
            if hit is not None and hit[0] == mk:
                return hit[1]
            man = render_manifest_v1(rec, packing, customs, verdict.outcome, verdict.rules, meter=self.meter) if self.code_version == 1 else render_manifest_v2(rec, packing, customs, verdict.outcome, verdict.rules, meter=self.meter)
            if remember:
                cache["manifest"] = (mk, man)
            return man

        if isinstance(rec, RefundTicket):
            bk = (rec.fare_cents, rec.used_cents, rec.tax_cents, rec.loyalty_tier)
            hit = cache.get("balance")
            if hit is not None and hit[0] == bk:
                bal = hit[1]
            else:
                bal = calc_refund_balance(rec, meter=self.meter)
                if remember:
                    cache["balance"] = (bk, bal)
            rk = (rec.ticket_id, rec.itinerary.origin, rec.itinerary.destination, rec.itinerary.flight_no, rec.channel, verdict.outcome, verdict.rules, bal["refundable_cents"], bal["fee"] if verdict.outcome == "waiver_refund" else 0)
            hit = cache.get("reply")
            if hit is not None and hit[0] == rk:
                return hit[1]
            rep = render_refund_reply(rec, bal, verdict.outcome, verdict.rules, meter=self.meter)
            if remember:
                cache["reply"] = (rk, rep)
            return rep
        raise TypeError(type(rec))


# --- CLIENT CODE: RIVAL WHOLE-DRAFT (3 TEAMS) ---


class RivalWholeDraft(_RivalMultiTeamBase):
    """Caches only final output by (code_version, record, verdict) across all 3 teams."""

    def upgrade_v2(self) -> None:
        self.code_version = 2
        self._caches.clear()

    def _to_case(self, rec: Any) -> Case:
        return _rival_case_extractor(rec)

    def _render(self, rec: Any, verdict: Verdict, cache: dict, *, remember: bool) -> Any:
        if verdict.outcome == "review":
            if remember:
                cache.clear()
            return None
        sig = (self.code_version, rec, verdict)
        hit = cache.get("out")
        if hit is not None and hit[0] == sig:
            return hit[1]
        if isinstance(rec, PurchaseRequest):
            b = calc_purchase_budget_v1(rec, meter=self.meter)
            out = build_purchase_packet_v1(rec, b, verdict.outcome, verdict.rules, meter=self.meter) if self.code_version == 1 else build_purchase_packet_v2(rec, b, verdict.outcome, verdict.rules, meter=self.meter)
        elif isinstance(rec, ShipmentOrder):
            p = build_packing_plan_v1(rec, meter=self.meter)
            if self.code_version == 1:
                c = build_customs_v1(rec, meter=self.meter)
                out = render_manifest_v1(rec, p, c, verdict.outcome, verdict.rules, meter=self.meter)
            else:
                c = build_customs_v2(rec, meter=self.meter)
                out = render_manifest_v2(rec, p, c, verdict.outcome, verdict.rules, meter=self.meter)
        elif isinstance(rec, RefundTicket):
            b = calc_refund_balance(rec, meter=self.meter)
            out = render_refund_reply(rec, b, verdict.outcome, verdict.rules, meter=self.meter)
        else:
            raise TypeError(type(rec))
        if remember:
            cache["out"] = (sig, out)
        return out


# --- BENCHMARK HARNESS ---
# Reissue Wrapper matching benchmark protocol
# ---------------------------------------------------------------------------


class ReissueAutoMultiTeam:
    def __init__(self, db_path: str = ":memory:"):
        self.meter = StepMeter()
        self.app = Adapter(db_path)
        bind_all_teams_reissue(self.app, self.meter)
        self.code_version = 1

    def close(self) -> None:
        self.app.close()

    def upgrade_v2(self) -> None:
        upgrade_v2_reissue(self.app, self.meter)
        self.code_version = 2

    def attach(self, records) -> None:
        self.app.attach(records)

    def load(self, records, rules, today: str) -> None:
        self.app.load(records, rules, today)

    def revise(self, rec: Any, version: int):
        return self.app.revise(rec, version)

    def finish(self, key: str, version: int):
        return self.app.finish(key, version)

    def get(self, key: str):
        return self.app.get(key)

    def draft(self, key: str) -> Any:
        return self.app.draft(key).value

    def preview(self, rules, today: str | None = None):
        plan, renders = self.app.preview(rules, today)
        return plan, {k: r.value for k, r in renders.items()}

    def approve(self, rules, token: str, today: str | None = None, *, by: str):
        return self.app.approve(rules, token, today, by=by)


# ---------------------------------------------------------------------------
# LOC Accounting & Paired Multi-Team Benchmark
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


def measure_multiteam_loc() -> dict:
    text = Path(__file__).read_text(encoding="utf-8")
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
    extractors = counts["CLIENT CODE: RIVAL CASE EXTRACTORS (3 TEAMS)"]
    return {
        "reissue_auto_3teams_client_loc": counts["CLIENT CODE: REISSUE AUTO (3 TEAMS VIA Adapter.bind)"],
        "rival_indexed_clean_3teams_client_loc": extractors + counts["CLIENT CODE: RIVAL EXPLICIT-DEP INDEXED WORKFLOW (3 TEAMS)"],
        "rival_whole_draft_3teams_client_loc": extractors + counts["CLIENT CODE: RIVAL WHOLE-DRAFT (3 TEAMS)"],
        "rival_case_extractors_loc": extractors,
        "rival_shared_runner_loc": counts["SHARED INFRASTRUCTURE: RIVAL MULTI-TEAM LEDGER RUNNER"],
        "reissue_adapter_library_loc": _count_code_lines((Path(__file__).resolve().parents[2] / "reissue" / "adapter.py").read_text(encoding="utf-8")),
        "manual_case_extractors": {"reissue_auto": 0, "rival_indexed_clean": 3, "rival_whole_draft": 3},
        "manual_dep_key_branches": {"reissue_auto": 0, "rival_indexed_clean": 11, "rival_whole_draft": 0},
    }


def _stats(values: list[float]) -> dict[str, float]:
    s = sorted(values)
    q1, _, q3 = quantiles(s, n=4, method="inclusive") if len(s) >= 2 else (s[0], s[0], s[0])
    return {"median": round(median(s), 3), "iqr": round(q3 - q1, 3), "min": round(s[0], 3), "max": round(s[-1], 3)}


def _run_one_system(cls, purchases, shipments, refunds, *, check_oracle: bool) -> dict:
    all_recs = [*purchases, *shipments, *refunds]
    key_of = lambda r: r.req_id if isinstance(r, PurchaseRequest) else (r.order_id if isinstance(r, ShipmentOrder) else r.ticket_id)
    wall: dict[str, float] = {}
    cpu: dict[str, float] = {}
    steps: dict[str, dict[str, int]] = {}
    stale = 0

    with tempfile.TemporaryDirectory() as td:
        db_path = str(Path(td) / "multiteam.sqlite")
        runner = cls(db_path)
        rec_map = {key_of(r): r for r in all_recs}

        # Phase 1: startup (load all 3 teams + initial drafts)
        runner.meter.reset()
        t0, c0 = perf_counter_ns(), process_time_ns()
        runner.load(all_recs, RULES_V1, DAY)
        drafts = {k: runner.draft(k) for k in rec_map}
        wall["startup"] = (perf_counter_ns() - t0) / 1e6
        cpu["startup"] = (process_time_ns() - c0) / 1e6
        steps["startup"] = runner.meter.snapshot()
        if check_oracle:
            for k, r in rec_map.items():
                v, exp = fresh_eval_any(r, RULES_V1, DAY, code_version=1)
                if drafts[k] != exp or runner.get(k).verdict != v:
                    stale += 1

        # Phase 2: live edits across all 3 teams (non-structural edits that should reuse upstream steps)
        runner.meter.reset()
        t0, c0 = perf_counter_ns(), process_time_ns()
        edited_keys = []
        for i in range(0, len(purchases), 8):
            r = replace(purchases[i], cost_center=f"CC-NEW-{i}")
            runner.revise(r, runner.get(r.req_id).version)
            rec_map[r.req_id] = r
            drafts[r.req_id] = runner.draft(r.req_id)
            edited_keys.append(r.req_id)
        for i in range(0, len(shipments), 8):
            r = replace(shipments[i], insurance_cents=(shipments[i].insurance_cents or 0) + 500)
            runner.revise(r, runner.get(r.order_id).version)
            rec_map[r.order_id] = r
            drafts[r.order_id] = runner.draft(r.order_id)
            edited_keys.append(r.order_id)
        for i in range(0, len(refunds), 8):
            r = replace(refunds[i], channel="phone")
            runner.revise(r, runner.get(r.ticket_id).version)
            rec_map[r.ticket_id] = r
            drafts[r.ticket_id] = runner.draft(r.ticket_id)
            edited_keys.append(r.ticket_id)
        wall["live_edits"] = (perf_counter_ns() - t0) / 1e6
        cpu["live_edits"] = (process_time_ns() - c0) / 1e6
        steps["live_edits"] = runner.meter.snapshot()
        if check_oracle:
            for k in edited_keys:
                v, exp = fresh_eval_any(rec_map[k], RULES_V1, DAY, code_version=1)
                if drafts[k] != exp or runner.get(k).verdict != v:
                    stale += 1

        # Phase 3: simultaneous 3-team policy cutover (preview + approve + redraft affected)
        runner.meter.reset()
        t0, c0 = perf_counter_ns(), process_time_ns()
        plan, rehearsed = runner.preview(RULES_V2)
        runner.approve(RULES_V2, plan.token, by="ops-lead")
        for ch in plan.changes:
            drafts[ch.key] = runner.draft(ch.key)
        wall["policy_cutover"] = (perf_counter_ns() - t0) / 1e6
        cpu["policy_cutover"] = (process_time_ns() - c0) / 1e6
        steps["policy_cutover"] = runner.meter.snapshot()
        changed_count = len(plan.changes)
        if check_oracle:
            for ch in plan.changes:
                v, exp = fresh_eval_any(rec_map[ch.key], RULES_V2, DAY, code_version=1)
                if rehearsed[ch.key] != exp or drafts[ch.key] != exp or runner.get(ch.key).verdict != v:
                    stale += 1

        # Phase 4: code revision v2 on purchase + shipment + conditional note/license edits
        runner.meter.reset()
        t0, c0 = perf_counter_ns(), process_time_ns()
        runner.upgrade_v2()
        v2_keys = []
        for i in range(0, len(purchases), 4):
            k = purchases[i].req_id
            r = rec_map[k]
            notes = {**r.notes, "sec_ticket": f"SEC-V2-{i}", "cfo_code": f"CFO-V2-{i}"}
            r2 = replace(r, notes=notes)
            runner.revise(r2, runner.get(k).version)
            rec_map[k] = r2
            drafts[k] = runner.draft(k)
            v2_keys.append(k)
        for i in range(0, len(shipments), 4):
            k = shipments[i].order_id
            r = rec_map[k]
            attrs = {**r.extra_attrs, "export_license": f"LIC-V2-{i}"}
            r2 = replace(r, extra_attrs=attrs)
            runner.revise(r2, runner.get(k).version)
            rec_map[k] = r2
            drafts[k] = runner.draft(k)
            v2_keys.append(k)
        wall["v2_code_rev_and_edits"] = (perf_counter_ns() - t0) / 1e6
        cpu["v2_code_rev_and_edits"] = (process_time_ns() - c0) / 1e6
        steps["v2_code_rev_and_edits"] = runner.meter.snapshot()
        if check_oracle:
            for k in v2_keys:
                v, exp = fresh_eval_any(rec_map[k], RULES_V2, DAY, code_version=2)
                if drafts[k] != exp or runner.get(k).verdict != v:
                    stale += 1

        # Phase 5: persisted restart + stale-version rejection + redraft up to 180 mixed cases
        runner.close()
        n_sample = min(60, len(purchases), len(shipments), len(refunds))
        sample_keys = [purchases[i].req_id for i in range(n_sample)] + [shipments[i].order_id for i in range(n_sample)] + [refunds[i].ticket_id for i in range(n_sample)]
        t0, c0 = perf_counter_ns(), process_time_ns()
        reopened = cls(db_path)
        reopened.upgrade_v2()
        reopened.attach(rec_map.values())
        reopened.meter.reset()
        for k in sample_keys:
            drafts[k] = reopened.draft(k)
        wall["worker_restart"] = (perf_counter_ns() - t0) / 1e6
        cpu["worker_restart"] = (process_time_ns() - c0) / 1e6
        steps["worker_restart"] = reopened.meter.snapshot()

        # Verify stale pre-cutover finish is rejected after restart
        changed_key = plan.changes[0].key
        stale_blocked = False
        try:
            reopened.finish(changed_key, 1)
        except Stale:
            stale_blocked = True
        if check_oracle:
            for k in sample_keys:
                v, exp = fresh_eval_any(rec_map[k], RULES_V2, DAY, code_version=2)
                if drafts[k] != exp or reopened.get(k).verdict != v:
                    stale += 1
        reopened.close()

    wall["ongoing_total"] = wall["live_edits"] + wall["policy_cutover"] + wall["v2_code_rev_and_edits"]
    cpu["ongoing_total"] = cpu["live_edits"] + cpu["policy_cutover"] + cpu["v2_code_rev_and_edits"]
    ongoing_steps = sum(sum(steps[p].values()) for p in ("live_edits", "policy_cutover", "v2_code_rev_and_edits"))
    return {
        "wall": wall,
        "cpu": cpu,
        "steps": steps,
        "ongoing_steps": ongoing_steps,
        "changed_count": changed_count,
        "stale_drafts": stale,
        "stale_finish_blocked": stale_blocked,
    }


def run_study(per_team: int = 400, rounds: int = 6) -> dict:
    purchases, shipments, refunds = make_heterogeneous_workload(per_team)
    systems = (
        ("reissue_auto", ReissueAutoMultiTeam),
        ("rival_indexed_clean", RivalIndexedClean),
        ("rival_whole_draft", RivalWholeDraft),
    )
    phases = ("startup", "live_edits", "policy_cutover", "v2_code_rev_and_edits", "ongoing_total", "worker_restart")
    wall_hist = {name: {p: [] for p in phases} for name, _ in systems}
    cpu_hist = {name: {p: [] for p in phases} for name, _ in systems}
    step_snap: dict[str, dict] = {}
    meta_info: dict[str, Any] = {}

    for r in range(rounds):
        order = list(systems)
        if r % 2 == 1:
            order.reverse()
        for name, cls in order:
            out = _run_one_system(cls, purchases, shipments, refunds, check_oracle=(r == 0))
            if r == 0:
                assert out["stale_drafts"] == 0, f"{name} produced stale drafts: {out['stale_drafts']}"
                assert out["stale_finish_blocked"], f"{name} failed to block stale finish"
                step_snap[name] = {**out["steps"], "ongoing_total": out["ongoing_steps"]}
                meta_info["policy_cutover_changes"] = out["changed_count"]
            for p in phases:
                wall_hist[name][p].append(out["wall"][p])
                cpu_hist[name][p].append(out["cpu"][p])

    def paired(a: str, b: str, hist: dict) -> dict:
        out = {}
        for p in phases:
            deltas = [x - y for x, y in zip(hist[a][p], hist[b][p])]
            ratios = [x / y for x, y in zip(hist[a][p], hist[b][p])]
            out[p] = {
                "delta_ms": _stats(deltas),
                "ratio_median": round(median(ratios), 3),
                "a_faster_rounds": sum(1 for d in deltas if d < 0),
                "total_rounds": rounds,
            }
        return out

    return {
        "workload": {
            "per_team": per_team,
            "total_records": per_team * 3,
            "teams": ["purchase", "shipment", "refund"],
            "rounds": rounds,
            "policy_cutover_changes": meta_info["policy_cutover_changes"],
        },
        "loc_and_maintenance": measure_multiteam_loc(),
        "steps": step_snap,
        "wall_ms": {name: {p: _stats(wall_hist[name][p]) for p in phases} for name, _ in systems},
        "cpu_ms": {name: {p: _stats(cpu_hist[name][p]) for p in phases} for name, _ in systems},
        "paired_wall_auto_vs_clean": paired("reissue_auto", "rival_indexed_clean", wall_hist),
        "paired_cpu_auto_vs_clean": paired("reissue_auto", "rival_indexed_clean", cpu_hist),
        "paired_wall_auto_vs_whole": paired("reissue_auto", "rival_whole_draft", wall_hist),
        "paired_cpu_auto_vs_whole": paired("reissue_auto", "rival_whole_draft", cpu_hist),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run 3-team heterogeneous Reissue benchmark.")
    parser.add_argument("--per-team", type=int, default=400)
    parser.add_argument("--rounds", type=int, default=6)
    args = parser.parse_args()
    print(json.dumps(run_study(per_team=args.per_team, rounds=args.rounds), indent=2))


if __name__ == "__main__":
    main()
