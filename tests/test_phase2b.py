"""Unit tests for Phase 2b deterministic extra analyses (EXT-01..EXT-14) and fixes."""

from __future__ import annotations

import csv
import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from engine.loader import load_requests, load_tables
from engine.main import process_case


def test_ext_05_and_ext_06_proposed_test_pricing_and_deadline():
    store = load_tables("dataset")
    reqs = {r["case_id"]: r for r in load_requests("dataset/marketing_requests.csv")}
    sreqs = {r["case_id"]: r for r in load_requests("dataset/sample_marketing_requests.csv")}

    # case_50: $22/arm + $6 once = $50 <= $51 unalloc; Jan 28 + 1 + 2 = Jan 31 <= Jan 31
    b50, _ = process_case(reqs["case_50"], store)
    c50 = b50["comparisons"][0]
    assert c50["status"] == "proposed"
    assert c50["comparison_id"] is None
    assert len(c50["arms"]) >= 2
    assert c50["estimated_cost_usd"] == 50
    assert c50["available_for_test_usd"] == 51
    assert c50["fits_budget"] is True
    assert c50["fits_deadline"] is True

    # case_88: $50 > $17 unalloc -> fits_budget False, fits_deadline True
    b88, _ = process_case(reqs["case_88"], store)
    c88 = b88["comparisons"][0]
    assert c88["estimated_cost_usd"] == 50
    assert c88["available_for_test_usd"] == 17
    assert c88["fits_budget"] is False
    assert c88["fits_deadline"] is True

    # case_138 vs case_426: Dec 10 + 1 + 2 = Dec 13 (True) vs Dec 11 + 1 + 2 = Dec 14 (False)
    b138, _ = process_case(reqs["case_138"], store)
    assert b138["comparisons"][0]["estimated_cost_usd"] == 46
    assert b138["comparisons"][0]["fits_budget"] is True
    assert b138["comparisons"][0]["fits_deadline"] is True

    b426, _ = process_case(reqs["case_426"], store)
    assert b426["comparisons"][0]["estimated_cost_usd"] == 46
    assert b426["comparisons"][0]["fits_budget"] is True
    assert b426["comparisons"][0]["fits_deadline"] is False
    assert b426["ext_06_test_feasibility"]["target_date"] == "2026-12-13"
    assert b426["ext_06_test_feasibility"]["result_date"] == "2026-12-14"

    # case_433: multi-slot total quote -> Accelerated ($22, Feb 25, 16<=17) fits
    b433, _ = process_case(reqs["case_433"], store)
    c433 = b433["comparisons"][0]
    assert c433["estimated_cost_usd"] == 22
    assert c433["available_for_test_usd"] == 30
    assert c433["fits_budget"] is True
    assert c433["fits_deadline"] is True
    assert b433["ext_06_test_feasibility"]["selected_slot"] == "Accelerated"

    # case_459: Standard misses Feb 25 (Feb 26); Accelerated has 13 < 16 available -> fits_deadline False
    b459, _ = process_case(reqs["case_459"], store)
    c459 = b459["comparisons"][0]
    assert c459["estimated_cost_usd"] == 28
    assert c459["available_for_test_usd"] == 30
    assert c459["fits_budget"] is True
    assert c459["fits_deadline"] is False
    assert len(b459["ext_06_test_feasibility"]["slots"]) == 2

    # case_91 vs case_113: $24/arm = $48 vs $27 (False) and $65 (True), no review date stated
    b91, _ = process_case(reqs["case_91"], store)
    c91 = b91["comparisons"][0]
    assert c91["estimated_cost_usd"] == 48
    assert c91["available_for_test_usd"] == 27
    assert c91["fits_budget"] is False
    assert "fits_deadline" not in c91

    b113, _ = process_case(reqs["case_113"], store)
    c113 = b113["comparisons"][0]
    assert c113["estimated_cost_usd"] == 48
    assert c113["available_for_test_usd"] == 65
    assert c113["fits_budget"] is True

    # sample case_636 / case_637
    b636, _ = process_case(sreqs["case_636"], store)
    assert b636["comparisons"][0]["estimated_cost_usd"] == 50
    assert b636["comparisons"][0]["available_for_test_usd"] == 60
    assert b636["comparisons"][0]["fits_budget"] is True

    b637, _ = process_case(sreqs["case_637"], store)
    assert b637["comparisons"][0]["estimated_cost_usd"] == 50
    assert b637["comparisons"][0]["available_for_test_usd"] == 30
    assert b637["comparisons"][0]["fits_budget"] is False

    # Unspecified focus -> varied = ["llm_to_choose"]
    b127, _ = process_case(reqs["case_127"], store)
    prop127 = [c for c in b127["comparisons"] if c["status"] == "proposed"][0]
    assert prop127["varied"] == ["llm_to_choose"]


def test_ext_07_completed_tests_and_pooling_verdicts():
    store = load_tables("dataset")
    reqs = {r["case_id"]: r for r in load_requests("dataset/marketing_requests.csv")}
    sreqs = {r["case_id"]: r for r in load_requests("dataset/sample_marketing_requests.csv")}

    # Sample case_01: analyzed + proposed in comparisons
    b01, _ = process_case(sreqs["case_01"], store)
    assert [c["status"] for c in b01["comparisons"]] == ["analyzed", "proposed"]
    ab01 = b01["ext_07_completed_tests"][0]
    assert ab01["comparison_id"] == "ab-test_01"
    assert ab01["arms_meeting_limit"] == ["arm_02"]
    assert ab01["arms"]["arm_01"]["primary"]["value"] == 6
    assert ab01["arms"]["arm_02"]["primary"]["value"] == 9

    # Sample case_32: confounded multi-element change (flavor + composition)
    b32, _ = process_case(sreqs["case_32"], store)
    ab32 = b32["ext_07_completed_tests"][0]
    assert ab32["is_isolated"] is False
    assert set(ab32["comparison"]["varied"]) == {"flavor", "composition"}

    # case_58: arm_02 not pooled (open publisher check + migration reconciliation pending)
    b58, _ = process_case(reqs["case_58"], store)
    ab58 = b58["ext_07_completed_tests"][0]
    assert ab58["arms"]["arm_02"]["pooling_verdict"] == "not_pooled"
    assert ab58["arms"]["arm_01"]["primary"]["value"] == 11.2
    assert ab58["arms"]["arm_02"]["primary"]["status"] == "unavailable"

    # case_161: arm_02 pooled cleanly despite measurement_definition reconciliation note difference
    b161, _ = process_case(reqs["case_161"], store)
    ab161 = b161["ext_07_completed_tests"][0]
    assert ab161["arms"]["arm_02"]["pooling_verdict"] == "pooled"
    assert ab161["arms"]["arm_02"]["qualifying_outcomes"] == 113
    assert ab161["arms"]["arm_02"]["secondary"]["numerator"] == 57
    assert ab161["arms"]["arm_02"]["secondary"]["denominator"] == 545
    assert ab161["arms"]["arm_02"]["secondary"]["meets_limit"] is False

    # case_219: contaminated audience expansion -> not pooled
    b219, _ = process_case(reqs["case_219"], store)
    ab219 = b219["ext_07_completed_tests"][0]
    assert ab219["arms"]["arm_02"]["pooling_verdict"] == "not_pooled"
    assert ab219["any_not_pooled"] is True

    # case_638: Clause (b) same-scope randomized -> pooled
    b638, _ = process_case(reqs["case_638"], store)
    ab638 = b638["ext_07_completed_tests"][0]
    assert ab638["arms"]["arm_02"]["pooling_verdict"] == "pooled"
    assert ab638["arms"]["arm_02"]["qualifying_outcomes"] == 27

    # case_41 ("credits a single creative edit", no EXT-07 template tag originally): still produces analyzed comparison
    b41, _ = process_case(reqs["case_41"], store)
    assert len(b41["ext_07_completed_tests"]) == 1
    assert b41["comparisons"][0]["status"] == "analyzed"


def test_elig_11_trigger_set_matches_elig11_cases_csv():
    store = load_tables("dataset")
    reqs = load_requests("dataset/marketing_requests.csv")
    csv_cases = {r["case_id"] for r in csv.DictReader(open("rules/elig11_cases.csv", encoding="utf-8"))}
    assert len(csv_cases) == 70
    assert {"case_138", "case_433", "case_459"} <= csv_cases

    eng_cases = set()
    for r in reqs:
        _, trace = process_case(r, store)
        if "ELIG-11" in trace["rules_triggered"]:
            eng_cases.add(r["case_id"])
    assert eng_cases == csv_cases


def test_ext_11_video_segments_ranked_and_formatted():
    store = load_tables("dataset")
    sreqs = {r["case_id"]: r for r in load_requests("dataset/sample_marketing_requests.csv")}
    reqs = {r["case_id"]: r for r in load_requests("dataset/marketing_requests.csv")}

    # Sample case_01: video-segment_02 (00:03-00:04, 36/690) ranks #1
    b01, _ = process_case(sreqs["case_01"], store)
    v01 = b01["ext_11_video"]
    assert v01["top_segment"]["segment_report_id"] == "video-segment_02"
    assert v01["top_segment"]["timestamp_range"] == "00:03-00:04"
    assert v01["top_segment"]["cta_clicks"] == 36
    assert v01["top_segment"]["playbacks_at_start"] == 690
    assert b01["creative_recommendations"][0]["source_id"] == "video-segment_02"

    # Sample case_34: tenths formatting 00:04-00:07.8, 29/549 = 5.28 per 100
    b34, _ = process_case(sreqs["case_34"], store)
    v34 = b34["ext_11_video"]
    assert v34["top_segment"]["segment_report_id"] == "video-segment_473"
    assert v34["top_segment"]["timestamp_range"] == "00:04-00:07.8"
    assert v34["top_segment"]["cta_clicks_per_100_playbacks"] == 5.28

    # Scored case_71: video segment metrics present and ranked
    b71, _ = process_case(reqs["case_71"], store)
    assert b71["ext_11_video"] is not None
    assert b71["ext_11_video"]["segments"][0]["rank"] == 1
    assert "video-segment_" in b71["ext_11_video"]["top_segment"]["segment_report_id"]


def test_elig_09_cases_91_and_113_are_media_floors_not_outcome_floors():
    store = load_tables("dataset")
    reqs = {r["case_id"]: r for r in load_requests("dataset/marketing_requests.csv")}
    for cid in ("case_91", "case_113"):
        _, trace = process_case(reqs[cid], store)
        assert "ELIG-09" not in trace["rules_triggered"]
        assert "EXT-05" in trace["rules_triggered"]


def test_ext_12_attribution_and_ext_08_peer_benchmarks():
    store = load_tables("dataset")
    reqs = {r["case_id"]: r for r in load_requests("dataset/marketing_requests.csv")}
    sreqs = {r["case_id"]: r for r in load_requests("dataset/sample_marketing_requests.csv")}

    # case_46: delivery_1963 is in ineligible scope_1081 with funnel outbound_click=1415
    b46, _ = process_case(reqs["case_46"], store)
    ext12_46 = b46["ext_12_attribution"]
    assert ext12_46["reference_extracts"][0]["delivery_id"] == "delivery_1963"
    assert ext12_46["reference_extracts"][0]["scope_eligible"] == 0
    assert ext12_46["reference_extracts"][0]["outcome_reports"][0]["stage"] == "funnel"
    assert ext12_46["reference_extracts"][0]["outcome_reports"][0]["count"] == 1415

    # Sample case_02: ineligible scope_35 delivery_20 has 30 kit requests
    b02, _ = process_case(sreqs["case_02"], store)
    assert any(d["delivery_id"] == "delivery_20" for d in b02["ext_12_attribution"]["ineligible_scope_deliveries"])

    # case_72: Meesho peer delivery_1984 fails comparability (48h/peer/audience)
    b72, _ = process_case(reqs["case_72"], store)
    ext08_72 = b72["ext_08_peer_benchmarks"]
    r1984 = [r for r in ext08_72["records"] if r["delivery_id"] == "delivery_1984"][0]
    assert r1984["is_peer"] is True
    assert r1984["comparable"] is False
    assert r1984["checks"]["measurement_definition"] is False

    # case_73: reference delivery_1988 funnel outbound_click -> not comparable
    b73, _ = process_case(reqs["case_73"], store)
    assert b73["ext_08_peer_benchmarks"]["records"][0]["checks"]["goal"] is False
    assert b73["ext_08_peer_benchmarks"]["any_comparable"] is False


def test_ext_01_02_04_14_and_bundle_selection():
    store = load_tables("dataset")
    reqs = {r["case_id"]: r for r in load_requests("dataset/marketing_requests.csv")}
    sreqs = {r["case_id"]: r for r in load_requests("dataset/sample_marketing_requests.csv")}

    # EXT-01: triggered on sample case_08 (1/16 = 6.25%, +1 = 12.5% > 9%) and NOT on non-triggered case_50
    b08, _ = process_case(sreqs["case_08"], store)
    t08 = [x for x in b08["ext_01_tolerance"]["candidates"] if x["funded"]][0]
    assert t08["max_tolerable_failures"] == 1
    assert t08["additional_tolerable_failures"] == 0
    assert t08["stress_test_plus_1_pct"] == 12.5
    assert t08["stress_test_plus_1_passes"] is False
    b50, _ = process_case(reqs["case_50"], store)
    assert b50["ext_01_tolerance"] is None

    # EXT-02: sample case_04 (ad_15 pending secondary loses on CPO $5.85 vs $3.94) and scored case_189
    b04, _ = process_case(sreqs["case_04"], store)
    p04 = b04["ext_02_counterfactual"]["pending_candidates"][0]
    assert p04["ad_variant_id"] == "ad_15"
    assert p04["can_beat_winner"] is False

    b189, _ = process_case(reqs["case_189"], store)
    assert b189["ext_02_counterfactual"] is not None
    assert len(b189["ext_02_counterfactual"]["pending_candidates"]) >= 1

    # EXT-04: sample case_05 (41.51 and 28.57 per $100) and case_34 (5.28 per 100 video starts)
    b05, _ = process_case(sreqs["case_05"], store)
    p100_05 = {x["outcomes_per_100_usd"] for x in b05["ext_04_per_100"]["outcomes_per_100_usd"]}
    assert {41.51, 28.57} <= p100_05

    b34, _ = process_case(sreqs["case_34"], store)
    assert b34["ext_04_per_100"]["video_cta_per_100_playbacks"][0]["cta_clicks_per_100_playbacks"] == 5.28

    # EXT-14: case_642 (best=0%, worst=2% <= 2% True) vs case_643 (best=1%, worst=3% <= 2% False)
    b642, _ = process_case(reqs["case_642"], store)
    u642 = b642["ext_14_uncertainty_bounds"]
    assert u642["best_case_pct"] == 0
    assert u642["worst_case_pct"] == 2
    assert u642["worst_case_passes"] is True
    assert u642["additional_tolerable_failures"] == 2

    b643, _ = process_case(reqs["case_643"], store)
    u643 = b643["ext_14_uncertainty_bounds"]
    assert u643["best_case_pct"] == 1
    assert u643["worst_case_pct"] == 3
    assert u643["worst_case_passes"] is False
    assert u643["additional_tolerable_failures"] == 1

    # Bundle selection metadata on case_293 & case_442
    b293, _ = process_case(reqs["case_293"], store)
    assert b293["bundle_selection"]["total_spend_usd"] == 120
    assert b293["bundle_selection"]["total_projected_outcomes"] == 20
    assert b293["bundle_selection"]["combined_secondary_pct"] == 10

    b442, _ = process_case(reqs["case_442"], store)
    assert b442["bundle_selection"]["total_spend_usd"] == 100
    assert b442["bundle_selection"]["total_projected_outcomes"] == 17
    assert b442["bundle_selection"]["combined_secondary_pct"] == 6.67
