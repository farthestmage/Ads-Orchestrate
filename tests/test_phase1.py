"""Unit tests for Phase 1 deterministic marketing allocation engine."""

from __future__ import annotations

import csv
import json
import sys
from fractions import Fraction
from pathlib import Path

import pytest

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from engine.allocation import alloc_01_qualifies, alloc_03_sort_key, alloc_04_greedy_fill
from engine.candidates import elig_01_classify_scopes, elig_04_resolve_caps
from engine.metrics import met_01_compute_primary, met_02_compute_secondary, met_03_primary_status, met_03_secondary_status
from engine.templates import classify_ad_limit_reason, classify_assignment_method, classify_measurement_definition
from engine.visibility import vis_03_latest_report, vis_04_is_unsettled, vis_05_active_ad_limit
from engine.writer import out_01_format_number, out_01_format_row


def test_vis_03_and_04_settled_pending_settled_no_fallback():
    reports = [
        {"report_id": "r1", "delivery_id": "d1", "metric": "m", "numerator": 85, "denominator": 100, "reported_on": "2026-11-09", "settles_on": None},
        {"report_id": "r2", "delivery_id": "d1", "metric": "m", "numerator": None, "denominator": 100, "reported_on": "2026-11-12", "settles_on": "2026-11-18"},
    ]
    latest = vis_03_latest_report(reports, "metric")
    assert latest["m"]["report_id"] == "r2"
    assert vis_04_is_unsettled(latest["m"], "numerator", "2026-11-13") is True


def test_vis_05_active_ad_limit_effective_gate_and_unknown_template():
    amb: list[str] = []
    rows = [
        {"limit_id": "l1", "scope_id": "s1", "ad_id": "a1", "effective_on": "2026-10-01", "reported_on": "2026-10-01", "max_spend_usd": 50.0, "remaining_capacity": None, "reason": "Current signed spend clearance for this placement."},
        {"limit_id": "l2", "scope_id": "s1", "ad_id": "a1", "effective_on": "2026-10-10", "reported_on": "2026-10-05", "max_spend_usd": 120.0, "remaining_capacity": None, "reason": "Next release for compatible case models in serviceable pin codes."},
    ]
    chosen = vis_05_active_ad_limit(rows, "2026-10-06", amb)
    assert chosen["limit_id"] == "l1"
    assert amb == []

    rows_unknown = [
        {"limit_id": "l3", "scope_id": "s1", "ad_id": "a1", "effective_on": "2026-10-01", "reported_on": "2026-10-01", "max_spend_usd": 50.0, "remaining_capacity": None, "reason": "Brand new never-seen custom clause XYZ"},
    ]
    vis_05_active_ad_limit(rows_unknown, "2026-10-06", amb)
    assert len(amb) == 1
    assert "Unrecognized ad_limits.reason" in amb[0]


def test_elig_01_04_05_scopes_and_remaining_capacity():
    scopes = [
        {"scope_id": "s1", "case_id": "c1", "eligible": 1, "max_spend_usd": 100.0},
        {"scope_id": "s2", "case_id": "c1", "eligible": 0, "max_spend_usd": None},
        {"scope_id": "s3", "case_id": None, "eligible": None, "max_spend_usd": None},
    ]
    cls = elig_01_classify_scopes(scopes, "c1")
    assert [s["scope_id"] for s in cls["eligible_client"]] == ["s1"]
    assert [s["scope_id"] for s in cls["closed_client"]] == ["s2"]
    assert [s["scope_id"] for s in cls["peer"]] == ["s3"]

    sc, ac = elig_04_resolve_caps(scopes[0], {"max_spend_usd": 55.0, "remaining_capacity": 12})
    assert sc == Fraction(100)
    assert ac == Fraction(55)

    sc0, ac0 = elig_04_resolve_caps(scopes[0], {"max_spend_usd": 55.0, "remaining_capacity": 0})
    assert ac0 == Fraction(0)


def test_met_02_exact_boundary_no_float_flip():
    # 1 / 10 == 10.0% <= 10.0% must pass even where float arithmetic might drift
    pct, meets = met_02_compute_secondary("confirmed", 1, 10, "<=", Fraction("10.0"))
    assert pct == Fraction(10)
    assert meets is True

    # 94 / 100 >= 94.0%
    pct2, meets2 = met_02_compute_secondary("confirmed", 94, 100, ">=", Fraction("94.0"))
    assert pct2 == Fraction(94)
    assert meets2 is True

    # Pending returns (None, None)
    assert met_02_compute_secondary("pending", 1, 10, "<=", Fraction("10.0")) == (None, None)


def test_met_03_unseen_measurement_definition_conservative():
    amb: list[str] = []
    cand = {
        "deliveries": [{"delivery_id": "d1", "spend_usd": 50.0}],
        "outcome_reports": [
            {"report_id": "o1", "stage": "outcome", "count": 10, "reported_on": "2026-05-01", "settles_on": None, "measurement_definition": "Totally unseen measurement text XYZ"}
        ],
        "pool_safe": True,
        "pool_note": None,
    }
    ctx = {"as_of": "2026-05-02", "objective": "cost_per_outcome", "outcome_value_usd": None}
    status, outcomes, _ = met_03_primary_status(cand, ctx, amb)
    assert status == "unavailable"
    assert outcomes is None
    assert len(amb) == 1


def test_met_01_net_value_and_alloc_02_per_dollar_ranking():
    # Reproduces net_value per-dollar ranking vs raw net_value
    v = Fraction(26)
    inc = Fraction(0)
    val_a, _ = met_01_compute_primary("net_value", "confirmed", Fraction(73), 16, v, inc)
    val_b, _ = met_01_compute_primary("net_value", "confirmed", Fraction(61), 15, v, inc)
    assert val_a == Fraction(343)  # higher raw
    assert val_b == Fraction(329)  # higher per-dollar: 329/61 > 343/73

    cand_a = {
        "scope_id": "s_a", "scope_row": {}, "ad_variant_id": "ad_1", "spend_usd": Fraction(73),
        "qualifying_outcomes": 16, "scope_cap_usd": Fraction(75), "ad_cap_usd": None,
        "pool_safe": True, "pool_note": None,
        "primary": {"name": "net_value", "raw_value": val_a, "unit": "USD", "status": "confirmed"},
        "secondary": {"name": "ret", "raw_value": Fraction(5), "unit": "percent", "status": "confirmed", "operator": "<=", "limit": Fraction(13), "meets_limit": True, "numerator": 1, "denominator": 20},
    }
    cand_b = {
        "scope_id": "s_b", "scope_row": {}, "ad_variant_id": "ad_1", "spend_usd": Fraction(61),
        "qualifying_outcomes": 15, "scope_cap_usd": Fraction(75), "ad_cap_usd": None,
        "pool_safe": True, "pool_note": None,
        "primary": {"name": "net_value", "raw_value": val_b, "unit": "USD", "status": "confirmed"},
        "secondary": {"name": "ret", "raw_value": Fraction(5), "unit": "percent", "status": "confirmed", "operator": "<=", "limit": Fraction(13), "meets_limit": True, "numerator": 1, "denominator": 20},
    }
    ctx = {"budget_usd": Fraction(125), "objective": "net_value", "secondary_operator": "<="}
    allocs, unalloc, annotated = alloc_04_greedy_fill([cand_a, cand_b], ctx, [])
    assert [(a["scope"]["scope_id"], int(a["allocation_usd"])) for a in allocs] == [("s_b", 75), ("s_a", 50)]
    assert unalloc == Fraction(0)


def test_alloc_03_exact_tie_break():
    # Equal primary score (78 / 635.16), secondary margin breaks tie (1.67% < 2.27% for <=)
    c1 = {
        "scope_id": "s1", "ad_variant_id": "ad_64", "spend_usd": Fraction("635.16"),
        "qualifying_outcomes": 78, "scope_cap_usd": Fraction(100), "ad_cap_usd": None,
        "pool_safe": True, "pool_note": None,
        "primary": {"name": "cost_per_outcome", "raw_value": Fraction("635.16") / 78, "unit": "USD", "status": "confirmed"},
        "secondary": {"name": "fail", "raw_value": Fraction("2.27"), "unit": "percent", "status": "confirmed", "operator": "<=", "limit": Fraction(5), "meets_limit": True},
    }
    c2 = {
        "scope_id": "s1", "ad_variant_id": "ad_63", "spend_usd": Fraction("635.16"),
        "qualifying_outcomes": 78, "scope_cap_usd": Fraction(100), "ad_cap_usd": None,
        "pool_safe": True, "pool_note": None,
        "primary": {"name": "cost_per_outcome", "raw_value": Fraction("635.16") / 78, "unit": "USD", "status": "confirmed"},
        "secondary": {"name": "fail", "raw_value": Fraction("1.67"), "unit": "percent", "status": "confirmed", "operator": "<=", "limit": Fraction(5), "meets_limit": True},
    }
    ranked = sorted([c1, c2], key=lambda c: alloc_03_sort_key(c, "cost_per_outcome", "<="))
    assert [c["ad_variant_id"] for c in ranked] == ["ad_63", "ad_64"]


def test_out_01_format_number_and_row():
    assert out_01_format_number(Fraction(55)) == 55
    assert out_01_format_number(Fraction(10, 3)) == 3.33
    assert out_01_format_number(None) is None
    assert out_01_format_number(Fraction(0)) == 0

    bundle = {
        "case_id": "case_test",
        "request_summary": {
            "budget_usd": 100,
            "objective": "cost_per_outcome",
            "secondary_metric": "err",
            "secondary_operator": "<=",
            "secondary_limit_pct": 10,
            "as_of": "2026-01-10",
        },
        "funded_placements": [],
        "unallocated_budget_usd": 100,
        "candidates": [
            {
                "ad_variant_id": "ad_1",
                "scope_id": "scope_1",
                "spend_usd": 50,
                "qualifying_outcomes": 0,
                "primary": {"name": "cost_per_outcome", "value": None, "unit": "USD", "status": "unavailable"},
                "secondary": {"name": "err", "value": 0, "unit": "percent", "status": "confirmed", "operator": "<=", "limit": 10, "meets_limit": True, "numerator": 0, "denominator": 10},
                "allocated_usd": 0,
                "unfunded_reason": "primary_unavailable",
            }
        ],
        "evidence_refs": [{"source_id": "case_test", "detail": "test"}],
        "ambiguities": [],
    }
    row = out_01_format_row(bundle)
    assert row["allocations_json"] == "[]"
    assert row["creative_recommendations_json"] == "[]"
    assert row["comparisons_json"] == "[]"
    dm = json.loads(row["decision_metrics_json"])
    assert dm[0]["primary"]["value"] is None
    assert dm[0]["secondary"]["value"] == 0
