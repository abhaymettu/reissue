"""Preexisting Shipment Manifest & Customs Packing application (real local computation).

Contains genuine structured business logic with conditional reads, cheap
domestic fast paths, heavier international multi-parcel packing + HS-code
tariff/customs aggregation, and three realistic code revisions (v1 -> v2 -> v3)
that add conditional reads and retire an old dependency.

Neither Reissue nor any rival may modify this domain logic.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field


# ---------------------------------------------------------------------------
# Domain records & outputs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Address:
    country: str
    region: str | None = None
    postal_code: str = "00000"
    commercial: bool = True
    remote_area: bool | None = None


@dataclass(frozen=True)
class CarrierTerms:
    code: str
    service_level: str  # "ground", "air", "express"
    hazmat_certified: bool | None = None
    priority_lane: bool = False


@dataclass(frozen=True)
class Package:
    sku: str
    qty: int
    weight_grams: int
    length_mm: int
    width_mm: int
    height_mm: int
    unit_value_cents: int
    hs_code: str | None = None
    hazmat_class: str | None = None
    fragile: bool = False


@dataclass(frozen=True)
class ShipmentOrder:
    order_id: str
    ship_date: str
    dispatcher: str
    destination: Address
    carrier: CarrierTerms
    packages: tuple[Package, ...]
    declared_value_cents: int
    customer_tier: str = "standard"  # "standard", "preferred", "enterprise"
    insurance_cents: int | None = None
    customs_broker: str | None = None
    extra_attrs: dict[str, str | int | bool | None] = field(default_factory=dict)


@dataclass(frozen=True)
class Carton:
    carton_no: int
    skus: tuple[str, ...]
    gross_grams: int
    volumetric_grams: int
    billable_grams: int
    fragile_pad: bool


@dataclass(frozen=True)
class PackingPlan:
    cartons: tuple[Carton, ...]
    total_gross_grams: int
    total_billable_grams: int
    total_units: int
    divisor_used: int


@dataclass(frozen=True)
class CustomsLine:
    hs_code: str
    units: int
    value_cents: int
    duty_cents: int
    vat_cents: int


@dataclass(frozen=True)
class CustomsDeclaration:
    international: bool
    broker: str | None
    lines: tuple[CustomsLine, ...]
    total_duty_cents: int
    total_vat_cents: int
    broker_fee_cents: int
    compliance_notes: tuple[str, ...]


@dataclass(frozen=True)
class ShipmentManifest:
    order_id: str
    ship_date: str
    dispatcher: str
    decision: str
    routing_lane: str
    total_billable_grams: int
    total_landed_fees_cents: int
    document: str
    citing_rules: tuple[str, ...]


class StepMeter:
    """Measures exact domain step invocations without modifying logic."""

    def __init__(self):
        self.counts: Counter[str] = Counter()

    def record(self, name: str) -> None:
        self.counts[name] += 1

    def reset(self) -> None:
        self.counts.clear()

    def snapshot(self) -> dict[str, int]:
        return dict(sorted(self.counts.items()))


# ---------------------------------------------------------------------------
# Reference tariff / VAT / fee tables (deterministic local business logic)
# ---------------------------------------------------------------------------

_DUTY_BPS_BY_COUNTRY_HS: dict[tuple[str, str], int] = {
    ("DE", "8471"): 250,
    ("DE", "8517"): 0,
    ("DE", "8542"): 450,
    ("DE", "9013"): 600,
    ("DE", "3926"): 650,
    ("GB", "8471"): 200,
    ("GB", "8517"): 0,
    ("GB", "8542"): 350,
    ("GB", "9013"): 500,
    ("GB", "3926"): 600,
    ("JP", "8471"): 0,
    ("JP", "8517"): 0,
    ("JP", "8542"): 300,
    ("JP", "9013"): 400,
    ("JP", "3926"): 480,
    ("CA", "8471"): 0,
    ("CA", "8517"): 0,
    ("CA", "8542"): 250,
    ("CA", "9013"): 350,
    ("CA", "3926"): 500,
}

_VAT_BPS_BY_COUNTRY: dict[str, int] = {
    "DE": 1900,
    "FR": 2000,
    "GB": 2000,
    "JP": 1000,
    "CA": 500,
}

_DUAL_USE_HS = frozenset({"8542", "9013"})
_EU_UK_COUNTRIES = frozenset({"DE", "FR", "GB"})

_ROUTING_LANES = {
    "standard_ground": "dock-ground",
    "priority_air": "dock-air-priority",
    "insured_express": "dock-express-vault",
    "customs_hold": "compliance-customs-desk",
    "hazmat_hold": "compliance-hazmat-desk",
}


# ---------------------------------------------------------------------------
# Step 1: Real Carton Bin-Packing & Dimensional Weight Calculation
# ---------------------------------------------------------------------------


def build_packing_plan_v1(
    order: ShipmentOrder,
    meter: StepMeter | None = None,
) -> PackingPlan:
    """v1/v2 packing: dimensional divisor depends on carrier.service_level."""
    if meter is not None:
        meter.record("packing")
    divisor = 5_000 if order.carrier.service_level in ("air", "express") else 6_000
    return _pack_cartons(order.packages, divisor)


def build_packing_plan_v3(
    order: ShipmentOrder,
    meter: StepMeter | None = None,
) -> PackingPlan:
    """v3 revision: enterprise orders use fixed flat-rate divisor (retires service_level read!)."""
    if meter is not None:
        meter.record("packing")
    if order.customer_tier == "enterprise":
        divisor = 5_500
    else:
        divisor = 5_000 if order.carrier.service_level in ("air", "express") else 6_000
    return _pack_cartons(order.packages, divisor)


def _pack_cartons(packages: tuple[Package, ...], divisor: int) -> PackingPlan:
    """First-fit-decreasing carton bin packing with fragile padding & dim weight."""
    max_carton_grams = 18_000
    units_expanded: list[tuple[int, int, str, bool]] = []
    for pkg in packages:
        pad_mm = 20 if pkg.fragile else 0
        vol_cm3 = ((pkg.length_mm + pad_mm) * (pkg.width_mm + pad_mm) * (pkg.height_mm + pad_mm)) // 1_000
        vol_grams = (vol_cm3 * 1_000 + divisor - 1) // divisor
        for _ in range(pkg.qty):
            units_expanded.append((pkg.weight_grams, vol_grams, pkg.sku, pkg.fragile))
    # Sort heaviest first (first-fit decreasing)
    units_expanded.sort(key=lambda u: (u[0], u[1], u[2]), reverse=True)

    bins: list[list[tuple[int, int, str, bool]]] = []
    bin_weights: list[int] = []
    for unit in units_expanded:
        placed = False
        for idx, cur_w in enumerate(bin_weights):
            if cur_w + unit[0] <= max_carton_grams:
                bins[idx].append(unit)
                bin_weights[idx] = cur_w + unit[0]
                placed = True
                break
        if not placed:
            bins.append([unit])
            bin_weights.append(unit[0])

    cartons: list[Carton] = []
    total_gross = 0
    total_billable = 0
    for c_idx, items in enumerate(bins, 1):
        tare = 350 + (150 if any(u[3] for u in items) else 0)
        gross = sum(u[0] for u in items) + tare
        vol = sum(u[1] for u in items)
        billable = max(gross, vol)
        total_gross += gross
        total_billable += billable
        cartons.append(
            Carton(
                carton_no=c_idx,
                skus=tuple(sorted(u[2] for u in items)),
                gross_grams=gross,
                volumetric_grams=vol,
                billable_grams=billable,
                fragile_pad=any(u[3] for u in items),
            )
        )

    return PackingPlan(
        cartons=tuple(cartons),
        total_gross_grams=total_gross,
        total_billable_grams=total_billable,
        total_units=len(units_expanded),
        divisor_used=divisor,
    )


# ---------------------------------------------------------------------------
# Step 2: Real Conditional Customs Declaration & Duty/VAT Rollup
# ---------------------------------------------------------------------------


def build_customs_v1(
    order: ShipmentOrder,
    meter: StepMeter | None = None,
) -> CustomsDeclaration:
    """v1 customs: domestic fast path skips HS rollup & broker; international aggregates tariffs."""
    if meter is not None:
        meter.record("customs")
    country = order.destination.country
    packages = order.packages
    if country == "US":
        notes: list[str] = []
        if any(p.hazmat_class is not None for p in packages):
            if order.carrier.hazmat_certified is not True:
                notes.append("domestic_hazmat_uncertified")
        return CustomsDeclaration(
            international=False,
            broker=None,
            lines=(),
            total_duty_cents=0,
            total_vat_cents=0,
            broker_fee_cents=0,
            compliance_notes=tuple(notes),
        )
    return _international_customs(country, None, order.carrier, packages, order.customs_broker, None)


def build_customs_v2(
    order: ShipmentOrder,
    meter: StepMeter | None = None,
) -> CustomsDeclaration:
    """v2/v3 revision: conditionally reads destination.region (EU/UK) and extra_attrs.get('export_license') (dual-use)."""
    if meter is not None:
        meter.record("customs")
    country = order.destination.country
    packages = order.packages
    if country == "US":
        notes: list[str] = []
        if any(p.hazmat_class is not None for p in packages):
            if order.carrier.hazmat_certified is not True:
                notes.append("domestic_hazmat_uncertified")
        return CustomsDeclaration(
            international=False,
            broker=None,
            lines=(),
            total_duty_cents=0,
            total_vat_cents=0,
            broker_fee_cents=0,
            compliance_notes=tuple(notes),
        )
    region = order.destination.region if country in _EU_UK_COUNTRIES else None
    has_dual_use = any((p.hs_code or "") in _DUAL_USE_HS for p in packages)
    export_license = order.extra_attrs.get("export_license") if has_dual_use else None
    return _international_customs(country, region, order.carrier, packages, order.customs_broker, export_license)


def _international_customs(
    country: str,
    region: str | None,
    carrier: CarrierTerms,
    packages: tuple[Package, ...],
    customs_broker: str | None,
    export_license: object,
) -> CustomsDeclaration:
    by_hs: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    has_hazmat = False
    has_dual_use = False
    for p in packages:
        hs = p.hs_code or "9999"
        by_hs[hs][0] += p.qty
        by_hs[hs][1] += p.qty * p.unit_value_cents
        if p.hazmat_class is not None:
            has_hazmat = True
        if hs in _DUAL_USE_HS:
            has_dual_use = True

    vat_bps = _VAT_BPS_BY_COUNTRY.get(country, 1500)
    lines: list[CustomsLine] = []
    tot_duty = 0
    tot_vat = 0
    for hs in sorted(by_hs):
        units, val = by_hs[hs]
        duty_bps = _DUTY_BPS_BY_COUNTRY_HS.get((country, hs), 500)
        duty = (val * duty_bps + 5_000) // 10_000
        vat = ((val + duty) * vat_bps + 5_000) // 10_000
        tot_duty += duty
        tot_vat += vat
        lines.append(CustomsLine(hs, units, val, duty, vat))

    broker_fee = 2_500 + 450 * len(lines) if customs_broker else 4_500 + 600 * len(lines)
    notes: list[str] = []
    if customs_broker is None:
        notes.append("carrier_default_broker")
    if has_hazmat and carrier.hazmat_certified is not True:
        notes.append("intl_hazmat_uncertified")
    if region in ("BAVARIA-FREEZONE", "NORTHERN-IRELAND"):
        notes.append(f"regional_protocol:{region}")
        broker_fee += 1_200
    if has_dual_use and export_license is None:
        notes.append("dual_use_license_missing")
    elif has_dual_use and export_license:
        notes.append(f"license:{export_license}")

    return CustomsDeclaration(
        international=True,
        broker=customs_broker,
        lines=tuple(lines),
        total_duty_cents=tot_duty,
        total_vat_cents=tot_vat,
        broker_fee_cents=broker_fee,
        compliance_notes=tuple(notes),
    )


# ---------------------------------------------------------------------------
# Step 3: Itemized Manifest Document Renderer (Conditional on Policy Outcome)
# ---------------------------------------------------------------------------


def render_manifest_v1(
    order: ShipmentOrder,
    packing: PackingPlan,
    customs: CustomsDeclaration,
    decision: str,
    citing_rules: tuple[str, ...],
    meter: StepMeter | None = None,
) -> ShipmentManifest:
    """v1 manifest renderer. Conditionally reads insurance_cents & destination.remote_area."""
    if meter is not None:
        meter.record("manifest")
    lane = _ROUTING_LANES[decision]
    lines = [
        f"MANIFEST {order.order_id} | DATE {order.ship_date} | DISPATCHER {order.dispatcher} | LANE {lane}",
        f"CARRIER {order.carrier.code} | DEST {order.destination.country}/{order.destination.postal_code} | "
        f"DECISION {decision} [{','.join(citing_rules)}]",
        f"PACKING cartons={len(packing.cartons)} units={packing.total_units} "
        f"gross={packing.total_gross_grams}g billable={packing.total_billable_grams}g div={packing.divisor_used}",
    ]
    for c in packing.cartons:
        pad = " [FRAGILE]" if c.fragile_pad else ""
        lines.append(
            f"  C{c.carton_no:02d}: {c.gross_grams}g/{c.billable_grams}g {','.join(c.skus)}{pad}"
        )
    if decision == "insured_express":
        ins = order.insurance_cents
        lines.append(f"INSURANCE declared_cents={ins if ins is not None else 0}")
    elif decision == "standard_ground":
        if order.destination.remote_area:
            lines.append("SURCHARGE remote_ground_delivery")
    landed = customs.total_duty_cents + customs.total_vat_cents + customs.broker_fee_cents
    if customs.international:
        lines.append(
            f"CUSTOMS broker={customs.broker or 'carrier'} duty={customs.total_duty_cents} "
            f"vat={customs.total_vat_cents} fee={customs.broker_fee_cents}"
        )
        for cl in customs.lines:
            lines.append(f"  HS {cl.hs_code}: qty={cl.units} val={cl.value_cents} duty={cl.duty_cents} vat={cl.vat_cents}")
    if customs.compliance_notes:
        lines.append(f"NOTES {';'.join(customs.compliance_notes)}")
    return ShipmentManifest(
        order_id=order.order_id,
        ship_date=order.ship_date,
        dispatcher=order.dispatcher,
        decision=decision,
        routing_lane=lane,
        total_billable_grams=packing.total_billable_grams,
        total_landed_fees_cents=landed,
        document="\n".join(lines),
        citing_rules=citing_rules,
    )


def render_manifest_v2(
    order: ShipmentOrder,
    packing: PackingPlan,
    customs: CustomsDeclaration,
    decision: str,
    citing_rules: tuple[str, ...],
    meter: StepMeter | None = None,
) -> ShipmentManifest:
    """v2/v3 revision: conditionally reads customer_tier (air/express) and carrier.priority_lane."""
    base = render_manifest_v1(order, packing, customs, decision, citing_rules, meter=meter)
    extra_lines: list[str] = []
    if decision in ("priority_air", "insured_express"):
        extra_lines.append(f"SLA tier={order.customer_tier} priority_lane={order.carrier.priority_lane}")
    elif order.carrier.priority_lane:
        extra_lines.append("SLA priority_lane=True")
    if not extra_lines:
        return base
    return ShipmentManifest(
        order_id=base.order_id,
        ship_date=base.ship_date,
        dispatcher=base.dispatcher,
        decision=base.decision,
        routing_lane=base.routing_lane,
        total_billable_grams=base.total_billable_grams,
        total_landed_fees_cents=base.total_landed_fees_cents,
        document=base.document + "\n" + "\n".join(extra_lines),
        citing_rules=base.citing_rules,
    )


# ---------------------------------------------------------------------------
# Deterministic Mixed Workload (Cheap Domestic + Heavier International)
# ---------------------------------------------------------------------------


def make_shipment_workload(count: int = 1_200, *, international_ratio: float = 0.5) -> list[ShipmentOrder]:
    """Generate realistic mixed domestic (cheap) and international (heavier) shipment orders."""
    countries_intl = ("DE", "FR", "GB", "JP", "CA")
    regions = {
        "DE": ("BERLIN", "BAVARIA-FREEZONE", "HAMBURG"),
        "FR": ("ILE-DE-FRANCE", "LYON"),
        "GB": ("LONDON", "NORTHERN-IRELAND"),
        "JP": ("TOKYO", "OSAKA"),
        "CA": ("ON", "BC"),
        "US": ("WI", "CA", "NY", "TX"),
    }
    hs_codes = ("8471", "8517", "8542", "9013", "3926")
    tiers = ("standard", "preferred", "enterprise")
    services = ("ground", "air", "express")
    orders: list[ShipmentOrder] = []

    intl_cutoff = int(round(international_ratio * 10))
    for i in range(count):
        is_intl = (i % 10) < intl_cutoff
        country = countries_intl[(i // 2) % len(countries_intl)] if is_intl else "US"
        reg_choices = regions[country]
        region = reg_choices[(i // 3) % len(reg_choices)]
        tier = tiers[i % len(tiers)]
        svc = services[(i // 5) % len(services)]
        hazmat_cert = None if i % 47 == 0 else (i % 5 != 0)
        remote = None if i % 31 == 0 else (i % 11 == 0)

        # Domestic orders: cheap 1-2 line items; international orders: 4-8 multi-qty parcels
        n_lines = (4 + (i % 5)) if is_intl else (1 + (i % 2))
        pkgs: list[Package] = []
        total_val = 0
        for j in range(n_lines):
            qty = (2 + ((i + j) % 4)) if is_intl else (1 + (j % 2))
            unit_val = 45_000 + ((i * 7 + j * 13) % 12) * 25_000
            total_val += qty * unit_val
            hs = hs_codes[(i + j) % len(hs_codes)] if is_intl else None
            haz = "CLASS-9" if (i % 19 == 0 and j == 0) else None
            pkgs.append(
                Package(
                    sku=f"SKU-{(i + j * 3) % 60:03d}",
                    qty=qty,
                    weight_grams=900 + ((i + j) % 7) * 850,
                    length_mm=220 + ((i + j) % 5) * 60,
                    width_mm=160 + ((i + j) % 4) * 45,
                    height_mm=110 + ((i + j) % 4) * 40,
                    unit_value_cents=unit_val,
                    hs_code=hs,
                    hazmat_class=haz,
                    fragile=((i + j) % 4 == 0),
                )
            )

        extra: dict[str, str | int | bool | None] = {}
        if is_intl and i % 3 == 0:
            extra["export_license"] = f"LIC-{2000 + (i % 50)}"
        orders.append(
            ShipmentOrder(
                order_id=f"SHP-{i:05d}",
                ship_date=f"2027-03-{1 + (i % 15):02d}",
                dispatcher=f"disp-{i % 4}",
                destination=Address(
                    country=country,
                    region=region,
                    postal_code=f"{10000 + (i * 37) % 89999}",
                    commercial=(i % 6 != 0),
                    remote_area=remote,
                ),
                carrier=CarrierTerms(
                    code="FDX" if svc != "ground" else "UPS",
                    service_level=svc,
                    hazmat_certified=hazmat_cert,
                    priority_lane=(i % 7 == 0),
                ),
                packages=tuple(pkgs),
                declared_value_cents=total_val,
                customer_tier=tier,
                insurance_cents=total_val if (i % 4 == 0) else None,
                customs_broker="DHL-BRK" if (is_intl and i % 3 != 0) else None,
                extra_attrs=extra,
            )
        )
    return orders
