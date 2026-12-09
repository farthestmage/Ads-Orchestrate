"""Unit tests for Phase 2a deterministic allocation rules."""

from __future__ import annotations

import sys
from fractions import Fraction
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from engine.allocation import abst_01_check_abstention, alloc_01_qualifies, alloc_04_greedy_fill
from engine.candidates import _check_multi_delivery_pooling, elig_04_resolve_caps, prec_01_apply_question_exclusions
from engine.loader import load_requests, load_tables
from engine.main import process_case
from engine.metrics import (
    alloc_07_resolve_block_price,
    evaluate_candidate_metrics,
    ext_03_project_outcomes,
    met_02_compute_secondary,
    met_03_secondary_status_for_rows,
)
from engine.visibility import vis_03_latest_outcome_report


def test_vis_03_excludes_operational_export_before_latest():
    amb: list[str] = []
    reports = [
        {
            "report_id": "o1",
            "delivery_id": "d1",
            "event": "ev",
            "stage": "outcome",
            "count": 23,
            "reported_on": "2026-01-26",
            "measurement_definition": "Signed seven-day reconciliation. One eligible kit request per household. Complete New York City cohort.",
        },
        {
            "report_id": "o2",
            "delivery_id": "d1",
            "event": "ev",
            "stage": "outcome",
            "count": 27,
            "reported_on": "2026-01-29",
            "measurement_definition": "Operational dashboard export. Rolling 14-day request submissions at refresh time. Includes repeated household submissions and pending model checks.",
        },
    ]
    chosen = vis_03_latest_outcome_report(reports, "ev", "d1", amb)
    assert chosen is not None
    assert chosen["report_id"] == "o1"
    assert amb == []


def test_vis_03_all_excluded_returns_none_and_logs_ambiguity():
    amb: list[str] = []
    reports = [
        {
            "report_id": "o2",
            "delivery_id": "d1",
            "event": "ev",
            "stage": "outcome",
            "count": 27,
            "reported_on": "2026-01-29",
            "measurement_definition": "Operational dashboard export. Rolling 14-day request submissions at refresh time. Includes repeated household submissions and pending model checks.",
        },
    ]
    chosen = vis_03_latest_outcome_report(reports, "ev", "d1", amb)
    assert chosen is None
    assert len(amb) == 1
    assert "VIS-03" in amb[0]


def test_pool_01_clause_b_allows_same_arm_randomized_and_blocks_contaminated():
    dels = [{"delivery_id": "d1"}, {"delivery_id": "d2"}]
    outs = [
        {"report_id": "o1", "measurement_definition": None},
        {"report_id": "o2", "measurement_definition": None},
    ]
    clean_ab = [
        {
            "comparison_id": "ab-test_638",
            "arm_id": "arm_02",
            "delivery_id": "d1",
            "assignment_method": "Arm B received a randomized share of “shoppers near participating parlours. Preferred language: Marathi”. The assigned treatment has multiple deliveries. Amul ran this ad in Nashik on 2026-05-11.",
        },
        {
            "comparison_id": "ab-test_638",
            "arm_id": "arm_02",
            "delivery_id": "d2",
            "assignment_method": "Amul ran this ad in Nashik on 2026-05-11. Arm B received a randomized share of “shoppers near participating parlours. Preferred language: Marathi”. The assigned treatment has multiple deliveries.",
        },
    ]
    amb: list[str] = []
    ok, note = _check_multi_delivery_pooling("s1", "a1", dels, outs, clean_ab, amb)
    assert ok is True
    assert note == "same_arm_randomized_clause_b"
    assert amb == []

    bad_ab = [
        {
            "comparison_id": "ab-test_219",
            "arm_id": "arm_02",
            "delivery_id": "d1",
            "assignment_method": "First treatment delivery. After the first treatment block, automatic audience expansion replenished the edit from the general Los Angeles install pool. The late delivery never used the first-install assignment roster. The retained part of the treatment was also paced to the high-intent pickup audience after assignment.",
        },
        {
            "comparison_id": "ab-test_219",
            "arm_id": "arm_02",
            "delivery_id": "d2",
            "assignment_method": "First treatment delivery. After the first treatment block, automatic audience expansion replenished the edit from the general Los Angeles install pool. The late delivery never used the first-install assignment roster. The retained part of the treatment was also paced to the high-intent pickup audience after assignment.",
        },
    ]
    ok2, note2 = _check_multi_delivery_pooling("s1", "a1", dels, outs, bad_ab, amb)
    assert ok2 is False
    assert note2 == "contaminated_prohibited"
    assert len(amb) == 1


def test_met_04_two_secondaries_missing_pending_and_zero_denominator():
    # Zero denominator on <= 0% limit must be unavailable, never a pass
    st, num, den = met_03_secondary_status_for_rows(
        [{"report_id": "sr1", "numerator": 0, "denominator": 0, "reported_on": "2026-10-20", "settles_on": None}],
        [{"delivery_id": "d1"}],
        True,
        None,
        "2026-10-23",
    )
    assert st == "unavailable"
    val, meets = met_02_compute_secondary(st, num, den, "<=", Fraction(0))
    assert val is None and meets is None

    # Candidate passing primary secondary (>= 95%) but missing or failing second secondary (live_mode_misrouting_rate <= 0%)
    cand_missing_second = {
        "scope_id": "s1",
        "ad_variant_id": "ad1",
        "deliveries": [{"delivery_id": "d1", "spend_usd": 100.0}],
        "outcome_reports": [{"report_id": "o1", "stage": "outcome", "count": 20, "reported_on": "2026-10-15", "settles_on": None, "measurement_definition": None}],
        "secondary_reports": [{"report_id": "sr1", "metric": "first_attempt_share", "numerator": 95, "denominator": 100, "reported_on": "2026-10-22", "settles_on": None}],
        "secondary_reports_by_metric": {
            "first_attempt_share": [{"report_id": "sr1", "metric": "first_attempt_share", "numerator": 95, "denominator": 100, "reported_on": "2026-10-22", "settles_on": None}],
        },
        "scope_cap_usd": Fraction(150),
        "ad_cap_usd": None,
        "pool_safe": True,
        "pool_note": None,
    }
    ctx = {
        "as_of": "2026-10-23",
        "objective": "cost_per_outcome",
        "outcome_value_usd": None,
        "incentive_cost_usd": Fraction(0),
        "secondary_metric": "first_attempt_share",
        "secondary_operator": ">=",
        "secondary_limit_pct": Fraction(95),
    }
    sw = {
        "extra_secondary_cap": {
            "enabled": True,
            "limits": [{"metric": "live_mode_misrouting_rate", "operator": "<=", "limit_pct": Fraction(0), "scope_level": "placement"}],
        }
    }
    ev = evaluate_candidate_metrics(cand_missing_second, ctx, [], sw)
    ok, reason = alloc_01_qualifies(ev, "cost_per_outcome")
    assert ok is False
    assert reason == "extra_secondary_live_mode_misrouting_rate_unavailable"

    # When second metric passes (0/376 <= 0%), qualifies!
    cand_missing_second["secondary_reports_by_metric"]["live_mode_misrouting_rate"] = [
        {"report_id": "sr2", "metric": "live_mode_misrouting_rate", "numerator": 0, "denominator": 376, "reported_on": "2026-10-15", "settles_on": None}
    ]
    ev2 = evaluate_candidate_metrics(cand_missing_second, ctx, [], sw)
    ok2, reason2 = alloc_01_qualifies(ev2, "cost_per_outcome")
    assert ok2 is True and reason2 is None


def test_prec_01_question_exclusions_narrow_even_with_positive_db_cap_and_abst_01():
    amb: list[str] = []
    cands = [
        {
            "scope_id": "s_bos",
            "scope_row": {"region": "Boston"},
            "ad_variant_id": "ad_1",
            "scope_cap_usd": Fraction(100),
            "ad_cap_usd": None,
            "pool_safe": True,
            "pool_note": None,
            "spend_usd": Fraction(50),
            "qualifying_outcomes": 10,
            "primary": {"name": "cost_per_outcome", "raw_value": Fraction(5), "unit": "USD", "status": "confirmed"},
            "secondary": {"name": "err", "raw_value": Fraction(2), "unit": "percent", "status": "confirmed", "operator": "<=", "limit": Fraction(10), "meets_limit": True},
        }
    ]
    sw = {
        "question_exclusions": {
            "enabled": True,
            "excluded_targets": [{"target_type": "region", "value": "Boston", "quote": "Boston is closed for this buy."}],
        },
        "unknown_templates": ["question:Unseen text"],
        "block_mode": {"enabled": False},
    }
    prec_01_apply_question_exclusions(cands, sw, amb)
    assert cands[0]["question_excluded"] is True
    assert len(amb) == 1
    ok, reason = alloc_01_qualifies(cands[0], "cost_per_outcome", sw)
    assert ok is False and reason == "question_excluded"

    # ABST-01: non-block unknown template -> no abstention; block-mode unknown template -> abstain
    assert abst_01_check_abstention(cands, amb, sw) == (False, None)
    sw["block_mode"]["enabled"] = True
    assert abst_01_check_abstention(cands, amb, sw) == (True, "unknown_template_in_block_mode")


def test_elig_09_min_confirmed_outcomes():
    cand_low = {
        "scope_id": "s1",
        "ad_variant_id": "ad1",
        "scope_cap_usd": Fraction(100),
        "ad_cap_usd": None,
        "pool_safe": True,
        "pool_note": None,
        "spend_usd": Fraction(40),
        "qualifying_outcomes": 8,
        "primary": {"name": "cost_per_outcome", "raw_value": Fraction(5), "unit": "USD", "status": "confirmed"},
        "secondary": {"name": "err", "raw_value": Fraction(2), "unit": "percent", "status": "confirmed", "operator": "<=", "limit": Fraction(10), "meets_limit": True},
    }
    sw = {"min_confirmed_outcomes": {"enabled": True, "min_outcomes": 9}}
    ok, reason = alloc_01_qualifies(cand_low, "cost_per_outcome", sw)
    assert ok is False and reason == "below_min_confirmed_outcomes_9"

    cand_low["qualifying_outcomes"] = 9
    ok2, reason2 = alloc_01_qualifies(cand_low, "cost_per_outcome", sw)
    assert ok2 is True and reason2 is None


def test_elig_08_shared_ad_group_cap():
    cands = [
        {
            "scope_id": "s1",
            "ad_variant_id": "ad_135",
            "scope_cap_usd": Fraction(150),
            "ad_cap_usd": Fraction(72),
            "pool_safe": True,
            "pool_note": None,
            "spend_usd": Fraction(50),
            "qualifying_outcomes": 20,
            "primary": {"name": "cost_per_outcome", "raw_value": Fraction("2.5"), "unit": "USD", "status": "confirmed"},
            "secondary": {"name": "err", "raw_value": Fraction(2), "unit": "percent", "status": "confirmed", "operator": "<=", "limit": Fraction(10), "meets_limit": True},
        },
        {
            "scope_id": "s1",
            "ad_variant_id": "ad_136",
            "scope_cap_usd": Fraction(150),
            "ad_cap_usd": Fraction(53),
            "pool_safe": True,
            "pool_note": None,
            "spend_usd": Fraction(50),
            "qualifying_outcomes": 15,
            "primary": {"name": "cost_per_outcome", "raw_value": Fraction("3.33"), "unit": "USD", "status": "confirmed"},
            "secondary": {"name": "err", "raw_value": Fraction(2), "unit": "percent", "status": "confirmed", "operator": "<=", "limit": Fraction(10), "meets_limit": True},
        },
    ]
    sw = {
        "shared_ad_group_cap": {
            "enabled": True,
            "groups": [{"ad_ids": ["ad_135", "ad_136"], "active_cap_usd": Fraction(110)}],
        }
    }
    ctx = {"budget_usd": Fraction(125), "objective": "cost_per_outcome", "secondary_operator": "<="}
    allocs, unalloc, annotated = alloc_04_greedy_fill(cands, ctx, [], sw)
    assert [(a["ad_variant_id"], int(a["allocation_usd"])) for a in allocs] == [("ad_135", 72), ("ad_136", 38)]
    assert unalloc == Fraction(15)


def test_met_07_hidden_per_ad_values_and_effective_gate():
    cand = {
        "scope_id": "s1",
        "ad_variant_id": "ad_09",
        "deliveries": [{"delivery_id": "d1", "spend_usd": 100.0}],
        "outcome_reports": [{"report_id": "o1", "stage": "outcome", "count": 10, "reported_on": "2026-12-15", "settles_on": None, "measurement_definition": None}],
        "secondary_reports": [{"report_id": "sr1", "metric": "err", "numerator": 1, "denominator": 50, "reported_on": "2026-12-15", "settles_on": None}],
        "secondary_reports_by_metric": {},
        "scope_cap_usd": Fraction(125),
        "ad_cap_usd": None,
        "pool_safe": True,
        "pool_note": None,
    }
    ctx = {
        "as_of": "2026-12-16",
        "objective": "net_value",
        "outcome_value_usd": None,
        "incentive_cost_usd": Fraction("0.55"),
        "secondary_metric": "err",
        "secondary_operator": "<=",
        "secondary_limit_pct": Fraction(10),
    }
    # Case A: already_net_of_incentive=True -> 10 * 22 - 100 = 120
    sw_net = {
        "hidden_per_ad_values": {
            "enabled": True,
            "per_ad_contributions": {"ad_09": {"contribution_usd": Fraction(22), "effective_on": "2026-12-15", "already_net_of_incentive": True}},
        }
    }
    ev_a = evaluate_candidate_metrics(cand, ctx, [], sw_net)
    assert ev_a["primary"]["status"] == "confirmed"
    assert ev_a["primary"]["raw_value"] == Fraction(120)

    # Case B: before incentive -> 10 * (22 - 0.55) - 100 = 114.5
    sw_gross = {
        "hidden_per_ad_values": {
            "enabled": True,
            "per_ad_contributions": {"ad_09": {"contribution_usd": Fraction(22), "effective_on": "2026-12-15", "already_net_of_incentive": False}},
        }
    }
    ev_b = evaluate_candidate_metrics(cand, ctx, [], sw_gross)
    assert ev_b["primary"]["raw_value"] == Fraction("114.5")

    # Case C: future effective_on > as_of -> unavailable + ambiguity
    amb: list[str] = []
    sw_fut = {
        "hidden_per_ad_values": {
            "enabled": True,
            "per_ad_contributions": {"ad_09": {"contribution_usd": Fraction(30), "effective_on": "2026-12-17", "already_net_of_incentive": False}},
        }
    }
    ev_c = evaluate_candidate_metrics(cand, ctx, amb, sw_fut)
    assert ev_c["primary"]["status"] == "unavailable"
    assert len(amb) == 1


def test_ext_03_and_alloc_07_block_mode_precedence_and_selection():
    assert ext_03_project_outcomes(Fraction(135), 160, Fraction("1024.2")) == 21
    assert ext_03_project_outcomes(Fraction(135), 220, Fraction("1024.2")) == 28

    amb: list[str] = []
    # Signed reason price $135 overrides disagreeing ad_cap_usd $120 and logs disagreement
    cand_101 = {
        "scope_id": "s1",
        "ad_variant_id": "ad_101",
        "deliveries": [{"delivery_id": "d1", "spend_usd": 1024.2}],
        "outcome_reports": [{"report_id": "o1", "stage": "outcome", "count": 160, "reported_on": "2026-07-20", "settles_on": None, "measurement_definition": None}],
        "secondary_reports": [{"report_id": "sr1", "metric": "cancel", "numerator": 5, "denominator": 100, "reported_on": "2026-07-20", "settles_on": None}],
        "secondary_reports_by_metric": {},
        "scope_cap_usd": Fraction(135),
        "ad_cap_usd": Fraction(120),
        "pool_safe": True,
        "pool_note": None,
    }
    cand_102 = {
        "scope_id": "s1",
        "ad_variant_id": "ad_102",
        "deliveries": [{"delivery_id": "d2", "spend_usd": 1024.2}],
        "outcome_reports": [{"report_id": "o2", "stage": "outcome", "count": 220, "reported_on": "2026-07-20", "settles_on": None, "measurement_definition": None}],
        "secondary_reports": [{"report_id": "sr2", "metric": "cancel", "numerator": 5, "denominator": 100, "reported_on": "2026-07-20", "settles_on": None}],
        "secondary_reports_by_metric": {},
        "scope_cap_usd": Fraction(135),
        "ad_cap_usd": Fraction(135),
        "pool_safe": True,
        "pool_note": None,
    }
    sw = {
        "block_mode": {
            "enabled": True,
            "block_prices_by_sa": {("s1", "ad_101"): {"reason_price": Fraction(135), "limit_id": "ad-limit_x"}},
        },
        "projection_needed": {"enabled": True},
        "hidden_per_ad_values": {
            "enabled": True,
            "per_ad_contributions": {
                "ad_101": {"contribution_usd": Fraction("9.20"), "effective_on": "2026-07-20", "already_net_of_incentive": False},
                "ad_102": {"contribution_usd": Fraction("6.30"), "effective_on": "2026-07-20", "already_net_of_incentive": False},
            },
        },
    }
    ctx = {
        "as_of": "2026-07-24",
        "budget_usd": Fraction(135),
        "objective": "net_value",
        "outcome_value_usd": None,
        "incentive_cost_usd": Fraction("0.55"),
        "secondary_metric": "cancel",
        "secondary_operator": "<=",
        "secondary_limit_pct": Fraction(8),
    }
    ev1 = evaluate_candidate_metrics(cand_101, ctx, amb, sw)
    ev2 = evaluate_candidate_metrics(cand_102, ctx, amb, sw)
    assert ev1["block_price_usd"] == Fraction(135)
    assert len(amb) == 1  # disagreement logged
    assert ev1["primary"]["status"] == "projected"
    assert ev1["primary"]["raw_value"] == Fraction("46.65")  # 21 * 8.65 - 135
    assert ev2["primary"]["raw_value"] == Fraction("26.00")  # 28 * 5.75 - 135

    allocs, unalloc, _ = alloc_04_greedy_fill([ev1, ev2], ctx, amb, sw)
    assert [(a["ad_variant_id"], int(a["allocation_usd"])) for a in allocs] == [("ad_101", 135)]
    assert unalloc == Fraction(0)


def test_alloc_08_bundle_mode_respects_overlaps_caps_and_per_market_limit():
    cands = [
        {"scope_id": "s_sea", "scope_row": {"region": "Seattle"}, "ad_variant_id": "ad_13", "scope_cap_usd": Fraction(80), "ad_cap_usd": Fraction(62)},
        {"scope_id": "s_bos", "scope_row": {"region": "Boston"}, "ad_variant_id": "ad_12", "scope_cap_usd": Fraction(64), "ad_cap_usd": None},
    ]
    sw = {
        "bundle_mode": {
            "enabled": True,
            "options": [
                {
                    "label": "Seattle video",
                    "legs": [{"scope_region": "Seattle", "ad_id": "ad_13", "spend_usd": Fraction(60), "projected_outcomes": 12, "projected_sec_num": 3, "projected_sec_den": 20}],
                    "overlaps_with": ["Two-market bundle"],
                },
                {
                    "label": "Boston text",
                    "legs": [{"scope_region": "Boston", "ad_id": "ad_12", "spend_usd": Fraction(60), "projected_outcomes": 8, "projected_sec_num": 1, "projected_sec_den": 20}],
                    "overlaps_with": ["Two-market bundle"],
                },
                {
                    "label": "Two-market bundle",
                    "legs": [
                        {"scope_region": "Seattle", "ad_id": "ad_13", "spend_usd": Fraction(42), "projected_outcomes": 10, "projected_sec_num": 1, "projected_sec_den": 12},
                        {"scope_region": "Boston", "ad_id": "ad_12", "spend_usd": Fraction(58), "projected_outcomes": 7, "projected_sec_num": 1, "projected_sec_den": 18},
                    ],
                    "overlaps_with": ["Seattle video", "Boston text"],
                },
            ],
        },
        "extra_secondary_cap": {
            "enabled": True,
            "limits": [{"metric": "uninstall", "operator": "<=", "limit_pct": Fraction(12), "scope_level": "per_market"}],
        },
    }
    ctx = {"budget_usd": Fraction(120), "objective": "max_confirmed_outcomes", "secondary_operator": "<=", "secondary_limit_pct": Fraction(10)}
    allocs, unalloc, _ = alloc_04_greedy_fill(cands, ctx, [], sw)
    assert {(a["scope"]["scope_id"], a["ad_variant_id"]): int(a["allocation_usd"]) for a in allocs} == {
        ("s_sea", "ad_13"): 42,
        ("s_bos", "ad_12"): 58,
    }
    assert unalloc == Fraction(20)


def test_elig_11_stub_logged_in_trace():
    store = load_tables("dataset")
    reqs = {r["case_id"]: r for r in load_requests("dataset/marketing_requests.csv")}
    bundle, trace = process_case(reqs["case_638"], store)
    assert "ELIG-11 stub" in trace["stubs_used"]
    assert "ELIG-11" in trace["rules_fired"]
    assert trace["unknown_templates"] == []
    # case_638 also verifies POOL-01 clause (b) pooling of ad_188
    assert bundle["funded_placements"][0]["ad_variant_id"] == "ad_188"


def test_pool_01_open_publisher_check_blocks_and_reconciliation_note_allows():
    store = load_tables("dataset")
    reqs = {r["case_id"]: r for r in load_requests("dataset/marketing_requests.csv")}

    # case_58: open publisher check + migration reconciliation pending must block pooling
    b58, _ = process_case(reqs["case_58"], store)
    c184 = [c for c in b58["candidates"] if c["ad_variant_id"] == "ad_184"][0]
    assert c184["primary"]["status"] == "unavailable"
    assert c184["secondary"]["status"] == "unavailable"
    assert any("POOL-01" in a for a in b58["ambiguities"])

    # case_161: measurement_definition [None, Signed return reconciliation...] on disjoint_reconciled arm must pool
    b161, _ = process_case(reqs["case_161"], store)
    c173 = [c for c in b161["candidates"] if c["ad_variant_id"] == "ad_173" and c["scope_id"] == "scope_208"][0]
    assert c173["primary"]["status"] == "confirmed"
    assert c173["qualifying_outcomes"] == 113
    assert c173["spend_usd"] == 638.85


def test_out_02_bundle_mode_funded_legs_report_projected_spend_and_outcomes():
    store = load_tables("dataset")
    reqs = {r["case_id"]: r for r in load_requests("dataset/marketing_requests.csv")}

    b293, _ = process_case(reqs["case_293"], store)
    funded_293 = {(c["scope_id"], c["ad_variant_id"]): c for c in b293["candidates"] if c["allocated_usd"] > 0}
    assert funded_293[("scope_291", "ad_13")]["spend_usd"] == 60
    assert funded_293[("scope_291", "ad_13")]["qualifying_outcomes"] == 12
    assert funded_293[("scope_291", "ad_13")]["primary"]["status"] == "projected"
    assert funded_293[("scope_291", "ad_13")]["primary"]["value"] == 12
    assert funded_293[("scope_292", "ad_12")]["spend_usd"] == 60
    assert funded_293[("scope_292", "ad_12")]["qualifying_outcomes"] == 8
    assert funded_293[("scope_292", "ad_12")]["primary"]["status"] == "projected"

    b442, _ = process_case(reqs["case_442"], store)
    funded_442 = {(c["scope_id"], c["ad_variant_id"]): c for c in b442["candidates"] if c["allocated_usd"] > 0}
    assert funded_442[("scope_293", "ad_13")]["spend_usd"] == 42
    assert funded_442[("scope_293", "ad_13")]["qualifying_outcomes"] == 10
    assert funded_442[("scope_293", "ad_13")]["primary"]["status"] == "projected"
    assert funded_442[("scope_294", "ad_12")]["spend_usd"] == 58
    assert funded_442[("scope_294", "ad_12")]["qualifying_outcomes"] == 7
    assert funded_442[("scope_294", "ad_12")]["primary"]["status"] == "projected"


def test_elig_04_null_scope_cap_on_eligible_scope_is_uncapped():
    sc_null, ac_none = elig_04_resolve_caps({"eligible": 1, "max_spend_usd": None}, None)
    assert sc_null is None and ac_none is None

    sc_zero, _ = elig_04_resolve_caps({"eligible": 1, "max_spend_usd": 0.0}, None)
    assert sc_zero == Fraction(0)

    cand_uncapped = {
        "scope_id": "s_null",
        "ad_variant_id": "ad_1",
        "scope_cap_usd": None,
        "ad_cap_usd": Fraction(80),
        "pool_safe": True,
        "pool_note": None,
        "spend_usd": Fraction(50),
        "qualifying_outcomes": 25,
        "primary": {"name": "cost_per_outcome", "raw_value": Fraction(2), "unit": "USD", "status": "confirmed"},
        "secondary": {"name": "err", "raw_value": Fraction(1), "unit": "percent", "status": "confirmed", "operator": "<=", "limit": Fraction(10), "meets_limit": True},
    }
    ctx = {"budget_usd": Fraction(145), "objective": "cost_per_outcome", "secondary_operator": "<="}
    allocs, unalloc, _ = alloc_04_greedy_fill([cand_uncapped], ctx, [], None)
    assert [(a["ad_variant_id"], int(a["allocation_usd"])) for a in allocs] == [("ad_1", 80)]
    assert unalloc == Fraction(65)
