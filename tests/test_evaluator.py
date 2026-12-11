"""Independent evaluator test suite (gold rows, planted errors, fallback, and report format)."""

from __future__ import annotations

import ast
import copy
import re
import sys
from fractions import Fraction
from pathlib import Path

from evaluator.checks_decision import (
    check_d3_scope_pool_caps,
    check_d5_question_constraints,
    check_d6_funded_metric_qualification,
    check_d7_optimality_and_ties,
    check_d8_empty_allocation_validity,
    check_elig11_creative_approval,
)
from evaluator.loader import load_dataset, load_output_csv
from evaluator.main import evaluate_dataset
from evaluator.models import CaseEvaluation, CheckResult
from evaluator.planted_tests import run_planted_error_suite
from evaluator.report import format_evaluation_markdown
from evaluator.switches import DetectedSwitches, detect_case_switches
from evaluator.visibility import (
    check_delivery_pooling,
    eval_fraction_operator,
    get_latest_outcome_report,
    recompute_all_case_candidates,
    recompute_candidate,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
DATASET_DIR = REPO_ROOT / "dataset"
SAMPLE_REQ = DATASET_DIR / "sample_marketing_requests.csv"
SAMPLE_OUT = DATASET_DIR / "sample_output.csv"
FULL_REQ = DATASET_DIR / "marketing_requests.csv"

FORBIDDEN_SIBLINGS = {
    "main", "templates", "switches", "unsupported", "visibility",
    "candidates", "metrics", "allocation", "writer", "engine", "agent",
}


def test_no_engine_imports() -> None:
    eval_dir = REPO_ROOT / "src" / "evaluator"
    for py_file in eval_dir.glob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(("engine.", "agent."))
                    assert alias.name not in FORBIDDEN_SIBLINGS
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    assert not node.module.startswith(("engine.", "agent."))
                    assert node.module not in FORBIDDEN_SIBLINGS


def test_gold_rows_pass_with_zero_fails() -> None:
    bundle = load_dataset(DATASET_DIR, SAMPLE_REQ)
    out_table = load_output_csv(SAMPLE_OUT)
    global_errors, evals = evaluate_dataset(bundle, out_table, max_stage=8)
    assert not global_errors
    assert len(evals) == 37
    fails = [e for e in evals if e.verdict == "FAIL"]
    assert not fails, f"Unexpected gold FAILs: {[(e.case_id, e.summary_reason) for e in fails]}"
    flags = [e for e in evals if e.verdict == "FLAG"]
    assert [f.case_id for f in flags] == ["case_32"]


def test_pure_python_simplex_fallback_without_scipy(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "scipy", None)
    monkeypatch.setitem(sys.modules, "scipy.optimize", None)
    bundle = load_dataset(DATASET_DIR, SAMPLE_REQ)
    out_table = load_output_csv(SAMPLE_OUT)
    global_errors, evals = evaluate_dataset(bundle, out_table, max_stage=8)
    assert not global_errors
    assert not [e for e in evals if e.verdict == "FAIL"]


def test_planted_errors_all_isolated() -> None:
    bundle = load_dataset(DATASET_DIR, SAMPLE_REQ)
    out_table = load_output_csv(SAMPLE_OUT)
    ok, lines = run_planted_error_suite(bundle, out_table)
    assert ok, "\n".join(lines)


def test_report_markdown_format() -> None:
    bundle = load_dataset(DATASET_DIR, SAMPLE_REQ)
    out_table = load_output_csv(SAMPLE_OUT)
    global_errors, evals = evaluate_dataset(bundle, out_table, max_stage=8)
    md = format_evaluation_markdown(
        evals,
        "dataset/sample_output.csv",
        "dataset/sample_marketing_requests.csv",
        global_errors,
    )
    lines = md.splitlines()
    assert any(l.startswith("PASS: 36 | FLAG: 1 | FAIL: 0 | Total: 37") for l in lines)
    case_lines = [l for l in lines if re.match(r"^case_\d+\s+\|", l)]
    assert len(case_lines) == 37
    for cl in case_lines:
        assert " | steps: " in cl


def test_vis03_excludes_operational_export_and_all_excluded_unavailable() -> None:
    bundle = load_dataset(DATASET_DIR, FULL_REQ)
    req164 = bundle.requests_by_id["case_164"]
    gov = get_latest_outcome_report(
        bundle, "delivery_923", req164["success_event"], req164["as_of"]
    )
    assert gov is not None
    assert gov["report_id"] == "outcome-report_1879"
    assert gov["count"] == 23

    # Synthetic all-excluded case -> primary unavailable
    b_copy = copy.deepcopy(bundle)
    b_copy.outcome_reports_by_delivery["delivery_923"] = [
        r for r in b_copy.outcome_reports_by_delivery["delivery_923"]
        if r["report_id"] == "outcome-report_5212"
    ]
    cand = recompute_candidate(b_copy, req164, "scope_400", "ad_01")
    assert cand is not None
    assert cand.primary_status == "unavailable"
    assert any("VIS-03" in n for n in cand.notes)


def test_pool01_clause_b_and_prohibited_cases() -> None:
    bundle = load_dataset(DATASET_DIR, FULL_REQ)
    # case_638: same-scope randomized arm without contamination -> allowed
    r638 = bundle.requests_by_id["case_638"]
    ok_638, _ = check_delivery_pooling(
        bundle, ["delivery_2469", "delivery_2470"], [None, None], r638["as_of"]
    )
    assert ok_638 is True

    # case_58: publisher check still open -> prohibited
    r58 = bundle.requests_by_id["case_58"]
    ok_58, _ = check_delivery_pooling(
        bundle, ["delivery_698", "delivery_699"], [None, None], r58["as_of"]
    )
    assert ok_58 is False

    # case_219: audience expansion replenished -> prohibited
    r219 = bundle.requests_by_id["case_219"]
    ok_219, _ = check_delivery_pooling(
        bundle, ["delivery_540", "delivery_541"], [None, None], r219["as_of"]
    )
    assert ok_219 is False


def test_met04_exact_fractions_multi_secondary_and_zero_den() -> None:
    assert eval_fraction_operator(Fraction(100, 3), "<=", 33.33) is False
    assert eval_fraction_operator(Fraction(100, 3), "<=", 33.34) is True

    bundle = load_dataset(DATASET_DIR, FULL_REQ)
    req382 = bundle.requests_by_id["case_382"]
    sw382 = detect_case_switches(bundle, req382)
    cands = recompute_all_case_candidates(
        bundle, req382, extra_secondary_specs=sw382.extra_secondary_caps
    )
    # ad_107 passes 95/100 >= 95% and 0/376 <= 0%; ad_108 fails 91/100 < 95%
    c107 = [c for c in cands.values() if c.ad_id == "ad_107"][0]
    c108 = [c for c in cands.values() if c.ad_id == "ad_108"][0]
    assert c107.meets_limit is True and all(ex["meets_limit"] is True for ex in c107.extra_secondary_results)
    assert c108.meets_limit is False

    # Zero denominator on live_mode_misrouting_rate (<= 0%) must be unavailable, never pass
    b_zero = copy.deepcopy(bundle)
    for r in b_zero.secondary_reports_by_delivery["delivery_1113"]:
        if r["metric"] == "live_mode_misrouting_rate":
            r["denominator"] = 0
    cands_z = recompute_all_case_candidates(
        b_zero, req382, extra_secondary_specs=sw382.extra_secondary_caps
    )
    c107_z = [c for c in cands_z.values() if c.ad_id == "ad_107"][0]
    lm_res = [ex for ex in c107_z.extra_secondary_results if ex["metric"] == "live_mode_misrouting_rate"][0]
    assert lm_res["status"] == "unavailable"
    assert lm_res["meets_limit"] is None
    parsed_bad = {
        "allocations_json": [{"ad_variant_id": "ad_107", "scope": {"scope_id": c107_z.scope_id}, "allocation_usd": 50.0}]
    }
    res_d6 = check_d6_funded_metric_qualification(b_zero, req382, parsed_bad, cands_z, sw=sw382)
    assert res_d6.severity == "FAIL"


def test_elig04_null_max_spend_usd_on_eligible_scope() -> None:
    bundle = load_dataset(DATASET_DIR, FULL_REQ)
    # case_63 has eligible=1, max_spend_usd=None (scope_345)
    req63 = bundle.requests_by_id["case_63"]
    sw63 = detect_case_switches(bundle, req63)
    cands63 = recompute_all_case_candidates(
        bundle, req63, extra_secondary_specs=sw63.extra_secondary_caps, block_mode=sw63.block_mode
    )
    parsed63 = {
        "allocations_json": [{"ad_variant_id": "ad_28", "scope": {"scope_id": "scope_345"}, "allocation_usd": 131.0}],
        "unallocated_budget_usd": 14.0,
    }
    assert check_d3_scope_pool_caps(bundle, parsed63).severity == "PASS"
    assert check_d7_optimality_and_ties(bundle, req63, parsed63, cands63, sw63).severity == "PASS"


def test_outcome_property_checks_block_bundle_caps_and_abst01() -> None:
    bundle = load_dataset(DATASET_DIR, FULL_REQ)

    # ALLOC-07 + EXT-03 + MET-07: case_59
    req59 = bundle.requests_by_id["case_59"]
    sw59 = detect_case_switches(bundle, req59)
    assert sw59.block_mode is True
    cands59 = recompute_all_case_candidates(
        bundle, req59, per_ad_contribution_override=sw59.per_ad_contributions, block_mode=True
    )
    c101 = cands59[("scope_340", "ad_101")]
    assert c101.block_price_usd == 135.0
    assert c101.projected_outcomes == 21
    assert c101.projected_primary_value == 46.65
    # Partial block fails D5
    p59_partial = {"allocations_json": [{"ad_variant_id": "ad_101", "scope": {"scope_id": "scope_340"}, "allocation_usd": 100.0}]}
    assert check_d5_question_constraints(bundle, req59, p59_partial, cands59, sw59).severity == "FAIL"
    # Suboptimal block (ad_102 = 26.00 < ad_101 = 46.65) fails D7
    p59_sub = {"allocations_json": [{"ad_variant_id": "ad_102", "scope": {"scope_id": "scope_340"}, "allocation_usd": 135.0}]}
    assert check_d7_optimality_and_ties(bundle, req59, p59_sub, cands59, sw59).severity == "FAIL"

    # ALLOC-08 + ELIG-10: case_442 (12% per-market cap disqualifies Seattle standalone 3/20=15%)
    req442 = bundle.requests_by_id["case_442"]
    sw442 = detect_case_switches(bundle, req442)
    assert sw442.bundle_mode is True and len(sw442.bundle_options) == 3
    p442_bad = {
        "allocations_json": [
            {"ad_variant_id": "ad_13", "scope": {"scope_id": "scope_293"}, "allocation_usd": 60.0},
            {"ad_variant_id": "ad_12", "scope": {"scope_id": "scope_294"}, "allocation_usd": 60.0},
        ]
    }
    assert check_d5_question_constraints(bundle, req442, p442_bad, {}, sw442).severity == "FAIL"
    p442_opt = {
        "allocations_json": [
            {"ad_variant_id": "ad_13", "scope": {"scope_id": "scope_293"}, "allocation_usd": 42.0},
            {"ad_variant_id": "ad_12", "scope": {"scope_id": "scope_294"}, "allocation_usd": 58.0},
        ]
    }
    assert check_d5_question_constraints(bundle, req442, p442_opt, {}, sw442).severity == "PASS"
    assert check_d7_optimality_and_ties(bundle, req442, p442_opt, {}, sw442).severity == "PASS"

    # ELIG-08: case_82 shared cap $110
    req82 = bundle.requests_by_id["case_82"]
    sw82 = detect_case_switches(bundle, req82)
    assert sw82.shared_ad_group_caps
    p82_over = {
        "allocations_json": [
            {"ad_variant_id": "ad_135", "scope": {"scope_id": "scope_1381"}, "allocation_usd": 72.0},
            {"ad_variant_id": "ad_136", "scope": {"scope_id": "scope_1381"}, "allocation_usd": 53.0},
        ]
    }
    assert check_d5_question_constraints(bundle, req82, p82_over, {}, sw82).severity == "FAIL"

    # ELIG-09: case_43 min 9 confirmed outcomes
    req43 = bundle.requests_by_id["case_43"]
    sw43 = detect_case_switches(bundle, req43)
    assert sw43.min_confirmed_outcomes == 9

    # MET-07: case_36 effective_on <= as_of and already_net=True
    req36 = bundle.requests_by_id["case_36"]
    sw36 = detect_case_switches(bundle, req36)
    assert sw36.per_ad_contributions == {"ad_09": (22.0, True), "ad_11": (25.0, True)}

    # Simplified ABST-01: uncertain cue + rationale validates empty allocation in D8
    sw_unc = DetectedSwitches(uncertain_cues=["unresolved template ambiguity"])
    res_d8 = check_d8_empty_allocation_validity(
        bundle, req36, {"allocations_json": [], "rationale": "Abstaining due to ambiguity."}, {}, sw=sw_unc
    )
    assert res_d8.severity == "PASS"


def test_elig11_flags_creative_approval_unverified_unless_fail() -> None:
    bundle = load_dataset(DATASET_DIR, FULL_REQ)
    req638 = bundle.requests_by_id["case_638"]
    sw638 = detect_case_switches(bundle, req638)
    assert sw638.creative_approval_required is True
    res = check_elig11_creative_approval(sw638)
    assert res.severity == "FLAG" and res.reason == "creative approval unverified"

    ev_flag = CaseEvaluation(case_id="case_638", results=[res, CheckResult("D1", "D", "PASS", "ok")])
    assert ev_flag.verdict == "FLAG"

    ev_fail = CaseEvaluation(case_id="case_638", results=[res, CheckResult("D1", "D", "FAIL", "bad")])
    assert ev_fail.verdict == "FAIL"

    # Approval-aware checks: approved_with_crop passes ELIG-11, funded unverified fails, unfunded missing flags
    req638_cands = recompute_all_case_candidates(bundle, req638)
    parsed_638_funded = {
        "allocations_json": [{"ad_variant_id": "ad_188", "scope": {"scope_id": "scope_1453"}, "allocation_usd": 150.0}],
        "unallocated_budget_usd": 0.0,
        "creative_recommendations_json": [],
    }
    approvals_ok = {
        ("case_638", "ad_188", "scope_1453"): {
            "case_id": "case_638", "ad_id": "ad_188", "scope_id": "scope_1453",
            "decision": "approved_with_crop", "crop": "top 76% of height",
            "observation": "Top 76% crop hides the other store address.", "source_model": "vision-test",
        },
        ("case_638", "ad_71", "scope_1453"): {
            "case_id": "case_638", "ad_id": "ad_71", "scope_id": "scope_1453",
            "decision": "not_approved", "crop": "",
            "observation": "Not selected.", "source_model": "vision-test",
        },
    }
    assert check_elig11_creative_approval(
        sw638, bundle=bundle, req=req638, parsed=parsed_638_funded, approvals_by_key=approvals_ok
    ).severity == "PASS"
    assert check_d7_optimality_and_ties(
        bundle, req638, parsed_638_funded, req638_cands, sw638, approvals_by_key=approvals_ok
    ).severity == "PASS"

    # When ad_188 is not_approved, funding ad_71 instead passes D7 (gate changes allocation)
    approvals_reject_winner = {
        ("case_638", "ad_188", "scope_1453"): {
            "case_id": "case_638", "ad_id": "ad_188", "scope_id": "scope_1453",
            "decision": "not_approved", "crop": "",
            "observation": "Rejected in fixture.", "source_model": "vision-test",
        },
        ("case_638", "ad_71", "scope_1453"): {
            "case_id": "case_638", "ad_id": "ad_71", "scope_id": "scope_1453",
            "decision": "approved_with_crop", "crop": "top 76% of height",
            "observation": "Top 76% crop hides the other store address.", "source_model": "vision-test",
        },
    }
    parsed_638_alt = {
        "allocations_json": [{"ad_variant_id": "ad_71", "scope": {"scope_id": "scope_1453"}, "allocation_usd": 150.0}],
        "unallocated_budget_usd": 0.0,
        "creative_recommendations_json": [],
    }
    assert check_d7_optimality_and_ties(
        bundle, req638, parsed_638_alt, req638_cands, sw638, approvals_by_key=approvals_reject_winner
    ).severity == "PASS"

    approvals_bad_funded = {
        **approvals_ok,
        ("case_638", "ad_188", "scope_1453"): {
            "case_id": "case_638", "ad_id": "ad_188", "scope_id": "scope_1453",
            "decision": "unverified", "crop": "", "observation": "Inconclusive", "source_model": "",
        },
    }
    assert check_elig11_creative_approval(
        sw638, bundle=bundle, req=req638, parsed=parsed_638_funded, approvals_by_key=approvals_bad_funded
    ).severity == "FAIL"

    approvals_missing_unfunded = {
        ("case_638", "ad_188", "scope_1453"): approvals_ok[("case_638", "ad_188", "scope_1453")],
    }
    assert check_elig11_creative_approval(
        sw638, bundle=bundle, req=req638, parsed=parsed_638_funded, approvals_by_key=approvals_missing_unfunded
    ).severity == "FLAG"
