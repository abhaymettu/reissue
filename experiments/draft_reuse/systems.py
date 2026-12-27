"""Three cleanly matched draft-reuse implementations plus separate omission probes.

All implementations share the exact same SQLite reissue.Ledger (identical
durability, policy indexing, preview/approve tokens, stale guards, and history),
isolating derived-work reuse, maintenance burden, and stale-draft risk.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from reissue import Adapter, Case, Ledger, Rule, Stale, TeamSpec, Verdict, decide, facts_from

from .manifest_app import (
    ShipmentManifest,
    ShipmentOrder,
    StepMeter,
    build_customs_v1,
    build_customs_v2,
    build_packing_plan_v1,
    build_packing_plan_v3,
    render_manifest_v1,
    render_manifest_v2,
)


# ---------------------------------------------------------------------------
# Independent Fresh-Evaluation Oracle (zero cache, zero proxy, zero dep table)
# ---------------------------------------------------------------------------


def fresh_evaluate(
    order: ShipmentOrder,
    rules: tuple[Rule, ...],
    today: str,
    *,
    code_version: int,
) -> tuple[Verdict, ShipmentManifest | None]:
    """Authoritative from-scratch policy + manifest evaluation for stale-reuse checks."""
    facts = facts_from(order, exclude=frozenset({"order_id", "ship_date", "dispatcher"}))
    case = Case(order.order_id, "shipment", order.ship_date, facts, order.dispatcher)
    verdict = decide(case, rules, today)
    if verdict.outcome == "review":
        return verdict, None
    packing = build_packing_plan_v1(order) if code_version < 3 else build_packing_plan_v3(order)
    if code_version == 1:
        customs = build_customs_v1(order)
        manifest = render_manifest_v1(order, packing, customs, verdict.outcome, verdict.rules)
    else:
        customs = build_customs_v2(order)
        manifest = render_manifest_v2(order, packing, customs, verdict.outcome, verdict.rules)
    return verdict, manifest


# --- CLIENT CODE: REISSUE AUTO-TRACKED ---


def make_auto_team_spec(meter: StepMeter) -> TeamSpec:
    return TeamSpec(
        kind="shipment",
        record_type=ShipmentOrder,
        key_of=lambda o: o.order_id,
        date_of=lambda o: o.ship_date,
        owner_of=lambda o: o.dispatcher,
        set_owner=lambda o, owner: replace(o, dispatcher=owner),
        exclude_fields=frozenset({"order_id", "ship_date", "dispatcher"}),
        output="manifest",
        steps={
            "packing": lambda ctx: build_packing_plan_v1(ctx.record, meter=meter),
            "customs": lambda ctx: build_customs_v1(ctx.record, meter=meter),
            "manifest": lambda ctx: render_manifest_v1(
                ctx.record, ctx.step("packing"), ctx.step("customs"), ctx.outcome, ctx.rules, meter=meter
            ),
        },
    )


def auto_v2_step_updates(meter: StepMeter) -> dict[str, Any]:
    return {
        "customs": lambda ctx: build_customs_v2(ctx.record, meter=meter),
        "manifest": lambda ctx: render_manifest_v2(
            ctx.record, ctx.step("packing"), ctx.step("customs"), ctx.outcome, ctx.rules, meter=meter
        ),
    }


def auto_v3_step_updates(meter: StepMeter) -> dict[str, Any]:
    return {
        "packing": lambda ctx: build_packing_plan_v3(ctx.record, meter=meter),
    }


# --- SHARED INFRASTRUCTURE: RIVAL LEDGER RUNNER ---


def _order_to_case_fast(order: ShipmentOrder) -> Case:
    """Fast hand-written Case extractor giving rivals identical optimization opportunity."""
    dest = order.destination
    car = order.carrier
    facts: dict[str, str | int] = {
        "declared_value_cents": order.declared_value_cents,
        "customer_tier": order.customer_tier,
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
    if order.insurance_cents is not None:
        facts["insurance_cents"] = order.insurance_cents
    if order.customs_broker is not None:
        facts["customs_broker"] = order.customs_broker
    for k, v in order.extra_attrs.items():
        if v is None:
            continue
        if isinstance(v, bool):
            facts[f"extra_attrs.{k}"] = "true" if v else "false"
        elif type(v) is int:
            facts[f"extra_attrs.{k}"] = v
        elif isinstance(v, str) and v.strip():
            facts[f"extra_attrs.{k}"] = v
    return Case(order.order_id, "shipment", order.ship_date, facts, order.dispatcher)


class _LedgerDraftRunner:
    """Shared Ledger persistence/cutover harness used identically by rival draft strategies."""

    def __init__(self, db_path: str = ":memory:"):
        self.db = Ledger(db_path)
        self.meter = StepMeter()
        self.code_version = 1
        self._records: dict[str, ShipmentOrder] = {}
        self._caches: dict[str, dict[str, tuple[Any, Any]]] = {}

    def close(self) -> None:
        self.db.close()

    def attach(self, orders: list[ShipmentOrder]) -> None:
        for o in orders:
            self._records[o.order_id] = o

    def load(self, orders: list[ShipmentOrder], rules: tuple[Rule, ...], today: str) -> None:
        cases = []
        for o in orders:
            self._records[o.order_id] = o
            cases.append(_order_to_case_fast(o))
        self.db.load(cases, rules, today)

    def revise(self, order: ShipmentOrder, version: int):
        p = self.db.revise(_order_to_case_fast(order), version)
        self._records[order.order_id] = order
        return p

    def transfer(self, key: str, version: int, owner: str):
        p = self.db.transfer(key, version, owner)
        if key in self._records:
            self._records[key] = replace(self._records[key], dispatcher=owner)
        return p

    def finish(self, key: str, version: int):
        p = self.db.finish(key, version)
        self._caches.pop(key, None)
        return p

    def get(self, key: str):
        return self.db.get(key)

    def pending(self):
        return self.db.pending()

    def rules(self, revision: int | None = None):
        return self.db.rules(revision)

    def _render_impl(self, order: ShipmentOrder, verdict: Verdict, cache: dict, *, remember: bool):
        raise NotImplementedError

    def draft(self, key: str) -> ShipmentManifest | None:
        prop = self.db.get(key)
        if prop.closed:
            raise Stale("cannot draft completed work")
        if key not in self._records:
            raise KeyError(f"{key}: order not attached")
        cache = self._caches.setdefault(key, {})
        return self._render_impl(self._records[key], prop.verdict, cache, remember=True)

    def preview(self, rules: tuple[Rule, ...], today: str | None = None):
        plan = self.db.preview(rules, today)
        rehearsed: dict[str, ShipmentManifest | None] = {}
        for c in plan.changes:
            cache_copy = dict(self._caches.get(c.key, {}))
            rehearsed[c.key] = self._render_impl(self._records[c.key], c.after, cache_copy, remember=False)
        return plan, rehearsed

    def approve(self, rules: tuple[Rule, ...], token: str, today: str | None = None, *, by: str):
        return self.db.approve(rules, token, today, by=by)


# --- CLIENT CODE: RIVAL WHOLE-DRAFT ---


class WholeDraftRunner(_LedgerDraftRunner):
    """Caches only the final manifest by (order, verdict, code_version). Zero dep maintenance."""

    def upgrade_code(self, version: int) -> None:
        self.code_version = version
        self._caches.clear()

    def _render_impl(self, order: ShipmentOrder, verdict: Verdict, cache: dict, *, remember: bool):
        if verdict.outcome == "review":
            if remember:
                cache.clear()
            return None
        sig = (self.code_version, order, verdict)
        hit = cache.get("manifest")
        if hit is not None and hit[0] == sig:
            return hit[1]
        packing = build_packing_plan_v1(order, meter=self.meter) if self.code_version < 3 else build_packing_plan_v3(order, meter=self.meter)
        if self.code_version == 1:
            customs = build_customs_v1(order, meter=self.meter)
            manifest = render_manifest_v1(order, packing, customs, verdict.outcome, verdict.rules, meter=self.meter)
        else:
            customs = build_customs_v2(order, meter=self.meter)
            manifest = render_manifest_v2(order, packing, customs, verdict.outcome, verdict.rules, meter=self.meter)
        if remember:
            cache["manifest"] = (sig, manifest)
        return manifest


# --- CLIENT CODE: RIVAL EXPLICIT DEPENDENCIES (WELL-MAINTAINED) ---


def _explicit_packing_key(order: ShipmentOrder, code_version: int) -> tuple:
    if code_version < 3:
        return (1, order.packages, order.carrier.service_level)
    if order.customer_tier == "enterprise":
        return (3, "enterprise", order.packages)
    return (3, order.customer_tier, order.packages, order.carrier.service_level)


def _explicit_customs_key(order: ShipmentOrder, code_version: int) -> tuple:
    country = order.destination.country
    if country == "US":
        has_haz = any(p.hazmat_class is not None for p in order.packages)
        return (1, "US", order.packages, order.carrier.hazmat_certified if has_haz else None)
    has_haz = any(p.hazmat_class is not None for p in order.packages)
    haz_cert = order.carrier.hazmat_certified if has_haz else None
    if code_version == 1:
        return (1, country, order.packages, order.customs_broker, haz_cert)
    region = order.destination.region if country in ("DE", "FR", "GB") else None
    has_dual = any((p.hs_code or "") in ("8542", "9013") for p in order.packages)
    lic = order.extra_attrs.get("export_license") if has_dual else None
    return (2, country, region, order.packages, order.customs_broker, haz_cert, lic)


def _explicit_manifest_key(order: ShipmentOrder, verdict: Verdict, packing, customs, code_version: int) -> tuple:
    cond_val = (
        order.insurance_cents
        if verdict.outcome == "insured_express"
        else (order.destination.remote_area if verdict.outcome == "standard_ground" else None)
    )
    base = (
        1 if code_version == 1 else 2,
        order.order_id,
        order.ship_date,
        order.dispatcher,
        order.carrier.code,
        order.destination.country,
        order.destination.postal_code,
        verdict.outcome,
        verdict.rules,
        cond_val,
        packing,
        customs,
    )
    if code_version == 1:
        return base
    tier = order.customer_tier if verdict.outcome in ("priority_air", "insured_express") else None
    return (*base, tier, order.carrier.priority_lane)


class CleanExplicitDepsRunner(_LedgerDraftRunner):
    """Well-maintained explicit dependency rival (100% synced across v1 -> v2 -> v3)."""

    def upgrade_code(self, version: int) -> None:
        self.code_version = version

    def _render_impl(self, order: ShipmentOrder, verdict: Verdict, cache: dict, *, remember: bool):
        if verdict.outcome == "review":
            if remember:
                cache.clear()
            return None

        pk = _explicit_packing_key(order, self.code_version)
        hit = cache.get("packing")
        if hit is not None and hit[0] == pk:
            packing = hit[1]
        else:
            packing = build_packing_plan_v1(order, meter=self.meter) if self.code_version < 3 else build_packing_plan_v3(order, meter=self.meter)
            if remember:
                cache["packing"] = (pk, packing)

        ck = _explicit_customs_key(order, self.code_version)
        hit = cache.get("customs")
        if hit is not None and hit[0] == ck:
            customs = hit[1]
        else:
            customs = build_customs_v1(order, meter=self.meter) if self.code_version == 1 else build_customs_v2(order, meter=self.meter)
            if remember:
                cache["customs"] = (ck, customs)

        mk = _explicit_manifest_key(order, verdict, packing, customs, self.code_version)
        hit = cache.get("manifest")
        if hit is not None and hit[0] == mk:
            return hit[1]
        if self.code_version == 1:
            manifest = render_manifest_v1(order, packing, customs, verdict.outcome, verdict.rules, meter=self.meter)
        else:
            manifest = render_manifest_v2(order, packing, customs, verdict.outcome, verdict.rules, meter=self.meter)
        if remember:
            cache["manifest"] = (mk, manifest)
        return manifest


# --- SEPARATE SAFETY PROBES: INJECTED EXPLICIT-DEP OMISSIONS ---


class OmissionExplicitRunner(CleanExplicitDepsRunner):
    """Strictly separate safety probe measuring four realistic explicit-dep maintenance faults."""

    def __init__(self, db_path: str = ":memory:", *, fault: str):
        super().__init__(db_path)
        assert fault in (
            "A_missing_v2_conditional_reads",
            "B_missed_deploy_version_bump",
            "C_coarse_overbroad_dep_key",
            "D_forgot_retire_v3_dep",
        )
        self.fault = fault

    def _render_impl(self, order: ShipmentOrder, verdict: Verdict, cache: dict, *, remember: bool):
        if verdict.outcome == "review":
            if remember:
                cache.clear()
            return None

        if self.fault == "D_forgot_retire_v3_dep":
            pk = (3 if self.code_version >= 3 else 1, order.customer_tier, order.packages, order.carrier.service_level)
        else:
            pk = _explicit_packing_key(order, self.code_version)

        hit = cache.get("packing")
        if hit is not None and hit[0] == pk:
            packing = hit[1]
        else:
            packing = build_packing_plan_v1(order, meter=self.meter) if self.code_version < 3 else build_packing_plan_v3(order, meter=self.meter)
            if remember:
                cache["packing"] = (pk, packing)

        if self.fault == "A_missing_v2_conditional_reads":
            ck = (2 if self.code_version >= 2 else 1, *_explicit_customs_key(order, 1)[1:])
        elif self.fault == "B_missed_deploy_version_bump":
            ck = _explicit_customs_key(order, 1)
        elif self.fault == "C_coarse_overbroad_dep_key":
            ck = (self.code_version, order.destination, order.carrier, order.packages, order.customs_broker, tuple(sorted(order.extra_attrs.items())))
        else:
            ck = _explicit_customs_key(order, self.code_version)

        hit = cache.get("customs")
        if hit is not None and hit[0] == ck:
            customs = hit[1]
        else:
            customs = build_customs_v1(order, meter=self.meter) if self.code_version == 1 else build_customs_v2(order, meter=self.meter)
            if remember:
                cache["customs"] = (ck, customs)

        if self.fault == "A_missing_v2_conditional_reads":
            mk = (2 if self.code_version >= 2 else 1, *_explicit_manifest_key(order, verdict, packing, customs, 1)[1:])
        elif self.fault == "B_missed_deploy_version_bump":
            mk = _explicit_manifest_key(order, verdict, packing, customs, 1)
        else:
            mk = _explicit_manifest_key(order, verdict, packing, customs, self.code_version)

        hit = cache.get("manifest")
        if hit is not None and hit[0] == mk:
            return hit[1]
        if self.code_version == 1:
            manifest = render_manifest_v1(order, packing, customs, verdict.outcome, verdict.rules, meter=self.meter)
        else:
            manifest = render_manifest_v2(order, packing, customs, verdict.outcome, verdict.rules, meter=self.meter)
        if remember:
            cache["manifest"] = (mk, manifest)
        return manifest


# --- CLIENT ADAPTER FACADE: REISSUE AUTO-TRACKED ---


class AutoTrackedRunner:
    """Thin client wrapper around reissue.Adapter."""

    def __init__(self, db_path: str = ":memory:"):
        self.meter = StepMeter()
        self.app = Adapter(db_path)
        self.app.register(make_auto_team_spec(self.meter))
        self.code_version = 1

    def close(self) -> None:
        self.app.close()

    def attach(self, orders: list[ShipmentOrder]) -> None:
        self.app.attach(orders)

    def upgrade_code(self, version: int) -> None:
        # Only replace steps that actually changed on each revision transition!
        if version >= 2 and self.code_version < 2:
            self.app.replace_steps("shipment", auto_v2_step_updates(self.meter))
        if version >= 3 and self.code_version < 3:
            self.app.replace_steps("shipment", auto_v3_step_updates(self.meter))
        self.code_version = version

    def load(self, orders: list[ShipmentOrder], rules: tuple[Rule, ...], today: str) -> None:
        self.app.load(orders, rules, today)

    def revise(self, order: ShipmentOrder, version: int):
        return self.app.revise(order, version)

    def transfer(self, key: str, version: int, owner: str):
        return self.app.transfer(key, version, owner)

    def finish(self, key: str, version: int):
        return self.app.finish(key, version)

    def get(self, key: str):
        return self.app.get(key)

    def pending(self):
        return self.app.pending()

    def rules(self, revision: int | None = None):
        return self.app.rules(revision)

    def draft(self, key: str) -> ShipmentManifest | None:
        return self.app.draft(key).value

    def preview(self, rules: tuple[Rule, ...], today: str | None = None):
        plan, renders = self.app.preview(rules, today)
        return plan, {k: r.value for k, r in renders.items()}

    def approve(self, rules: tuple[Rule, ...], token: str, today: str | None = None, *, by: str):
        return self.app.approve(rules, token, today, by=by)
