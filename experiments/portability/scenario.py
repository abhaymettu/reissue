"""Deterministic two-team purchase approval scenarios and scaled workloads.

Used identically by the independent oracle, raw Reissue integration, strong
ordinary indexed rival, and bridged Reissue integration.
"""

from __future__ import annotations

from dataclasses import replace

from .oracle import PolicyRule, RangePredicate
from .preexisting_app import (
    AgencyInfo,
    Deliverable,
    HardwarePO,
    LineItem,
    MarketingPO,
    VendorInfo,
)

DAY_0 = "2027-02-01"
DAY_EXPIRE = "2027-02-11"


# ---------------------------------------------------------------------------
# Policies
# ---------------------------------------------------------------------------

POLICY_V1: tuple[PolicyRule, ...] = (
    PolicyRule("hw-small", "hardware_po", "auto_approve", {"amount_band": "under_mid"}, priority=0),
    PolicyRule("hw-mid", "hardware_po", "manager_signoff", {"amount_band": "mid_to_25k"}, priority=0),
    PolicyRule("hw-large", "hardware_po", "vp_signoff", {"amount_band": "25k_plus"}, priority=0),
    PolicyRule("mkt-small", "marketing_po", "auto_approve", {"spend_band": "under_2500"}, priority=0),
    PolicyRule("mkt-large", "marketing_po", "director_signoff", {"spend_band": "2500_plus"}, priority=0),
)

# Event 1: New hardware exception OUTSIDE anything Policy v1 ever retrieved.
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
POLICY_V2: tuple[PolicyRule, ...] = (*POLICY_V1, EXPORT_FREEZE)

# Event 3: Team 2 new exception + corroboration + conflict.
PRIVACY_SAAS = PolicyRule(
    "privacy-saas-data",
    "marketing_po",
    "privacy_review",
    {"channel": "saas", "agency.uses_customer_data": "true"},
    priority=10,
)
PRIVACY_CORROBORATE = PolicyRule(
    "dpo-saas-mirror",
    "marketing_po",
    "privacy_review",
    {"channel": "saas", "agency.uses_customer_data": "true"},
    priority=10,
)
PRIVACY_CONFLICT = PolicyRule(
    "dpo-saas-mirror",
    "marketing_po",
    "legal_hold",
    {"channel": "saas", "agency.uses_customer_data": "true"},
    priority=10,
)
POLICY_V3: tuple[PolicyRule, ...] = (*POLICY_V2, PRIVACY_SAAS)
POLICY_V3_CORROB: tuple[PolicyRule, ...] = (*POLICY_V3, PRIVACY_CORROBORATE)
POLICY_V3_CONFLICT: tuple[PolicyRule, ...] = (*POLICY_V3, PRIVACY_CONFLICT)

# Maintenance Change M1: New policy rules on preexisting attributes never previously queried.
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
POLICY_M1: tuple[PolicyRule, ...] = (*POLICY_V2, PRIVACY_SAAS, VENDOR_UNVERIFIED, AGENCY_NO_MSA)

# Maintenance Change M2: Wholly new intake field absent from preexisting POs.
AI_SUBPROCESSOR_HOLD = PolicyRule(
    "ai-subprocessor-check",
    "marketing_po",
    "privacy_review",
    {"extra_attrs.ai_subprocessor": "yes"},
    priority=20,
)
POLICY_M2: tuple[PolicyRule, ...] = (*POLICY_M1, AI_SUBPROCESSOR_HOLD)

# Maintenance Change M4: Numeric threshold shift ($5,000 -> $7,500).
# Native range version (for oracle & range-capable indexed rival):
POLICY_M4_RANGES: tuple[PolicyRule, ...] = (
    PolicyRule("hw-small", "hardware_po", "auto_approve", ranges=(RangePredicate("amount_cents", max_exclusive=750_000),), priority=0),
    PolicyRule("hw-mid", "hardware_po", "manager_signoff", ranges=(RangePredicate("amount_cents", min_inclusive=750_000, max_exclusive=2_500_000),), priority=0),
    PolicyRule("hw-large", "hardware_po", "vp_signoff", ranges=(RangePredicate("amount_cents", min_inclusive=2_500_000),), priority=0),
    PolicyRule("mkt-small", "marketing_po", "auto_approve", {"spend_band": "under_2500"}, priority=0),
    PolicyRule("mkt-large", "marketing_po", "director_signoff", {"spend_band": "2500_plus"}, priority=0),
)


# ---------------------------------------------------------------------------
# Curated Edge-Case Dataset
# ---------------------------------------------------------------------------


def curated_records() -> list[HardwarePO | MarketingPO]:
    return [
        # Hardware POs
        HardwarePO(
            po_id="HW-101",
            requested_on="2027-02-01",
            buyer="alice",
            cost_center="CC-ENG-1",
            amount_cents=420_000,
            line_items=(LineItem("GPU-A", 2, 200_000, True),),
            tax_rate_bps=500,
            vendor=VendorInfo("V-CN1", country="restricted", tier="preferred", sanctions_checked=True),
            category="compute",
            urgent=False,
            security_review="passed",
        ),
        HardwarePO(
            po_id="HW-102-DONE",
            requested_on="2027-02-01",
            buyer="alice",
            cost_center="CC-ENG-1",
            amount_cents=310_000,
            line_items=(LineItem("GPU-B", 1, 300_000, True),),
            tax_rate_bps=500,
            vendor=VendorInfo("V-CN1", country="restricted", tier="preferred", sanctions_checked=True),
            category="compute",
            urgent=False,
            security_review="passed",
        ),
        HardwarePO(
            po_id="HW-103-MISSING-COUNTRY",
            requested_on="2027-02-02",
            buyer="bob",
            cost_center="CC-ENG-2",
            amount_cents=400_000,
            line_items=(LineItem("SRV-1", 1, 400_000, False),),
            tax_rate_bps=0,
            vendor=VendorInfo("V-TBD", country=None, tier="standard", sanctions_checked=None),
            category="compute",
            urgent=False,
            security_review="pending",
        ),
        HardwarePO(
            po_id="HW-104-MISSING-CAT",
            requested_on="2027-02-03",
            buyer="bob",
            cost_center="CC-ENG-2",
            amount_cents=620_000,  # Between $5k and $7.5k: flips on M4 threshold shift!
            line_items=(LineItem("RACK-2", 2, 310_000, False),),
            tax_rate_bps=0,
            vendor=VendorInfo("V-CN2", country="restricted", tier="standard", sanctions_checked=True),
            category=None,
            urgent=False,
            security_review="passed",
        ),
        HardwarePO(
            po_id="HW-105-LAPTOP-NO-COUNTRY",
            requested_on="2027-02-02",
            buyer="alice",
            cost_center="CC-IT-1",
            amount_cents=250_000,
            line_items=(LineItem("LAP-1", 1, 250_000, True),),
            tax_rate_bps=800,
            vendor=VendorInfo("V-US1", country=None, tier="preferred", sanctions_checked=True),
            category="laptop",  # Falsifies category=compute -> must NOT enter review!
            urgent=False,
            security_review="passed",
        ),
        HardwarePO(
            po_id="HW-106-OUT-OF-WINDOW",
            requested_on="2027-02-20",
            buyer="alice",
            cost_center="CC-ENG-3",
            amount_cents=650_000,  # Also flips on M4 ($5k -> $7.5k)
            line_items=(LineItem("GPU-C", 1, 650_000, False),),
            tax_rate_bps=0,
            vendor=VendorInfo("V-CN1", country="restricted", tier="unverified", sanctions_checked=False),
            category="compute",
            urgent=False,
            security_review="passed",
        ),
        HardwarePO(
            po_id="HW-107-UNVERIFIED",
            requested_on="2027-02-04",
            buyer="carol",
            cost_center="CC-ENG-4",
            amount_cents=180_000,
            line_items=(LineItem("SW-1", 3, 60_000, True),),
            tax_rate_bps=700,
            vendor=VendorInfo("V-NEW", country="US", tier="unverified", sanctions_checked=True),
            category="network",
            urgent=False,
            security_review="passed",
        ),
        HardwarePO(
            po_id="HW-108-US-COMPUTE",
            requested_on="2027-02-05",
            buyer="carol",
            cost_center="CC-ENG-4",
            amount_cents=680_000,  # Between $5k and $7.5k: flips on M4!
            line_items=(LineItem("GPU-US", 2, 340_000, True),),
            tax_rate_bps=600,
            vendor=VendorInfo("V-US2", country="US", tier="preferred", sanctions_checked=True),
            category="compute",
            urgent=False,
            security_review="passed",
        ),
        # Marketing POs (Team 2)
        MarketingPO(
            request_id="MKT-201",
            submitted_on="2027-02-01",
            coordinator="dana",
            campaign_code="Q1-LAUNCH",
            spend_cents=180_000,
            deliverables=(Deliverable("analytics-seat", 180_000, 0),),
            quarter="2027Q1",
            agency=AgencyInfo("AG-1", region="US", msa_on_file=True, uses_customer_data=True),
            channel="saas",
        ),
        MarketingPO(
            request_id="MKT-202-MISSING-DATA-FLAG",
            submitted_on="2027-02-02",
            coordinator="dana",
            campaign_code="Q1-GROWTH",
            spend_cents=210_000,
            deliverables=(Deliverable("cdp-tool", 200_000, 500),),
            quarter="2027Q1",
            agency=AgencyInfo("AG-2", region="EU", msa_on_file=True, uses_customer_data=None),
            channel="saas",
        ),
        MarketingPO(
            request_id="MKT-203-NO-MSA",
            submitted_on="2027-02-03",
            coordinator="eli",
            campaign_code="Q1-BRAND",
            spend_cents=320_000,
            deliverables=(Deliverable("booth-design", 300_000, 667),),
            quarter="2027Q1",
            agency=AgencyInfo("AG-3", region="UK", msa_on_file=False, uses_customer_data=False),
            channel="events",
        ),
        MarketingPO(
            request_id="MKT-204-UNRELATED-FINISH",
            submitted_on="2027-02-01",
            coordinator="eli",
            campaign_code="Q1-SEARCH",
            spend_cents=150_000,
            deliverables=(Deliverable("search-ads", 150_000, 0),),
            quarter="2027Q1",
            agency=AgencyInfo("AG-4", region="US", msa_on_file=True, uses_customer_data=False),
            channel="paid_search",
        ),
    ]


# ---------------------------------------------------------------------------
# Scaled Workload Generator
# ---------------------------------------------------------------------------


def scaled_records(count: int = 2_000) -> list[HardwarePO | MarketingPO]:
    """Deterministic multi-team workload (60% HardwarePO, 40% MarketingPO)."""
    records: list[HardwarePO | MarketingPO] = []
    hw_categories = ("laptop", "network", "monitor", "compute", "storage")
    hw_countries = ("US", "DE", "JP", "CA", "UK", "restricted")
    mkt_channels = ("paid_search", "events", "influencer", "saas")
    mkt_regions = ("US", "EU", "UK", "APAC")

    for i in range(count):
        day_str = f"2027-02-{1 + (i % 20):02d}"
        if i % 5 < 3:
            # Hardware PO
            amt = [180_000, 340_000, 620_000, 1_400_000, 3_100_000][i % 5]
            cat = None if i % 97 == 0 else hw_categories[(i // 3) % len(hw_categories)]
            if i % 83 == 0:
                country = None
            elif i % 37 == 0:
                country = "restricted"
            else:
                country = hw_countries[i % 5]
            tier = "unverified" if i % 53 == 0 else ("preferred" if i % 2 == 0 else "standard")
            sanctions = None if i % 71 == 0 else (i % 19 != 0)
            records.append(
                HardwarePO(
                    po_id=f"SHW-{i:05d}",
                    requested_on=day_str,
                    buyer=f"buyer-{i % 6}",
                    cost_center=f"CC-{100 + (i % 12)}",
                    amount_cents=amt,
                    line_items=(LineItem(f"SKU-{i % 40}", 1 + (i % 4), amt // (1 + (i % 4)), True),),
                    tax_rate_bps=500 + (i % 4) * 100,
                    vendor=VendorInfo(f"V-{i % 90:03d}", country=country, tier=tier, sanctions_checked=sanctions),
                    category=cat,
                    urgent=(i % 17 == 0),
                    security_review="passed" if i % 7 != 0 else "pending",
                )
            )
        else:
            # Marketing PO
            spend = [120_000, 210_000, 480_000, 950_000][i % 4]
            chan = None if i % 89 == 0 else mkt_channels[(i // 2) % len(mkt_channels)]
            uses_data = None if i % 79 == 0 else (i % 23 == 0)
            msa = None if i % 67 == 0 else (i % 41 != 0)
            records.append(
                MarketingPO(
                    request_id=f"SMKT-{i:05d}",
                    submitted_on=day_str,
                    coordinator=f"coord-{i % 4}",
                    campaign_code=f"CMP-{i % 25:02d}",
                    spend_cents=spend,
                    deliverables=(Deliverable(f"deliv-{i % 15}", spend, (i % 3) * 250),),
                    quarter="2027Q1",
                    agency=AgencyInfo(
                        f"AG-{i % 60:03d}",
                        region=mkt_regions[i % len(mkt_regions)],
                        msa_on_file=msa,
                        uses_customer_data=uses_data,
                    ),
                    channel=chan,
                )
            )
    return records
