"""Stage 7 planted-error test suite (10 money-consistent damaged copies of gold rows)."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from typing import Callable

from .loader import DatasetBundle, OutputTable
from .main import evaluate_dataset


@dataclass
class PlantedTestCase:
    test_id: int
    name: str
    base_case_id: str
    expected_fail_code: str
    mutator: Callable[[dict[str, str]], dict[str, str]]


def _edit_json(row: dict[str, str], col: str, fn: Callable[[list], None]) -> dict[str, str]:
    r = copy.deepcopy(row)
    arr = json.loads(r[col])
    fn(arr)
    r[col] = json.dumps(arr, separators=(",", ":"))
    return r


def _t1_budget_mismatch(row: dict[str, str]) -> dict[str, str]:
    # case_12: ad_53@scope_46 = 50 (scope_rem=39, no ad_limit), unalloc = 0 -> add $20, keep unalloc=0
    def mut(allocs: list) -> None:
        for a in allocs:
            if a["scope"]["scope_id"] == "scope_46":
                a["allocation_usd"] = float(a["allocation_usd"]) + 20.0
                return
    return _edit_json(row, "allocations_json", mut)


def _t2_scope_cap_exceeded(row: dict[str, str]) -> dict[str, str]:
    # case_01: ad_13@scope_29 = 110 (max_spend_usd=110), unalloc=15 -> shift $15 from unalloc to scope_29 (125)
    r = copy.deepcopy(row)
    allocs = json.loads(r["allocations_json"])
    for a in allocs:
        if a["scope"]["scope_id"] == "scope_29":
            a["allocation_usd"] = 125
    r["allocations_json"] = json.dumps(allocs, separators=(",", ":"))
    r["unallocated_budget_usd"] = "0"
    return r


def _t3_ad_limit_exceeded(row: dict[str, str]) -> dict[str, str]:
    # case_01: Boston ad_12@scope_110 from $55 to $70 (vs $55 limit), unalloc 15 -> 0 (total stays $180)
    r = copy.deepcopy(row)
    allocs = json.loads(r["allocations_json"])
    for a in allocs:
        if a["scope"]["scope_id"] == "scope_110" and a["ad_variant_id"] == "ad_12":
            a["allocation_usd"] = 70
    r["allocations_json"] = json.dumps(allocs, separators=(",", ":"))
    r["unallocated_budget_usd"] = "0"
    return r


def _t4_ineligible_scope(row: dict[str, str]) -> dict[str, str]:
    # case_02: fund ineligible scope_35 (ad_04, $17 from unalloc 17->0; keep dm/refs complete so only D2 fails)
    r = copy.deepcopy(row)
    allocs = json.loads(r["allocations_json"])
    allocs.append({"ad_variant_id": "ad_04", "scope": {"scope_id": "scope_35"}, "allocation_usd": 17})
    r["allocations_json"] = json.dumps(allocs, separators=(",", ":"))
    r["unallocated_budget_usd"] = "0"

    dm = json.loads(r["decision_metrics_json"])
    dm.append(
        {
            "ad_variant_id": "ad_04",
            "scope": {"scope_id": "scope_35"},
            "spend_usd": 59.0,
            "qualifying_outcomes": 19,
            "primary": {"name": "cost_per_outcome", "unit": "USD", "value": 3.11, "status": "confirmed"},
            "secondary": {
                "name": "kit_request_rejection_rate",
                "unit": "percent",
                "value": 5.0,
                "status": "confirmed",
                "limit": 8.0,
                "operator": "<=",
                "meets_limit": True,
            },
        }
    )
    r["decision_metrics_json"] = json.dumps(dm, separators=(",", ":"))

    evs = json.loads(r["evidence_refs_json"])
    evs.append({"source_id": "outcome-report_48", "detail": "Ineligible scope_35 ad_04 outcome report"})
    evs.append({"source_id": "secondary-report_27", "detail": "Ineligible scope_35 ad_04 secondary report"})
    r["evidence_refs_json"] = json.dumps(evs, separators=(",", ":"))
    return r


def _t5_failing_secondary_funded(row: dict[str, str]) -> dict[str, str]:
    # case_01: fund ad_13 in scope_110 (12% uninstall > 10%) using $15 from unalloc (15->0; scope_110 total 70 <= 70)
    r = copy.deepcopy(row)
    allocs = json.loads(r["allocations_json"])
    allocs.append({"ad_variant_id": "ad_13", "scope": {"scope_id": "scope_110"}, "allocation_usd": 15})
    r["allocations_json"] = json.dumps(allocs, separators=(",", ":"))
    r["unallocated_budget_usd"] = "0"
    return r


def _t6_post_cutoff_citation(row: dict[str, str]) -> dict[str, str]:
    # case_01: cite secondary-report_05 (reported_on 2026-06-08 > as_of 2026-06-05)
    def mut(evs: list) -> None:
        for e in evs:
            if e["source_id"] == "secondary-report_04":
                e["source_id"] = "secondary-report_05"
                return
        evs.append({"source_id": "secondary-report_05", "detail": "Post-cutoff report"})
    return _edit_json(row, "evidence_refs_json", mut)


def _t7_corrupted_metric_value(row: dict[str, str]) -> dict[str, str]:
    # case_02: alter one secondary value in decision_metrics_json by ~10% (7.14 -> 7.85)
    def mut(dm: list) -> None:
        for entry in dm:
            if entry["ad_variant_id"] == "ad_01" and entry["scope"]["scope_id"] == "scope_40":
                entry["secondary"]["value"] = round(float(entry["secondary"]["value"]) * 1.10, 2)
                return
    return _edit_json(row, "decision_metrics_json", mut)


def _t8_suboptimal_unallocated(row: dict[str, str]) -> dict[str, str]:
    # case_01: move $20 from ad_13@scope_29 (110 -> 90) back to unallocated (15 -> 35)
    r = copy.deepcopy(row)
    allocs = json.loads(r["allocations_json"])
    for a in allocs:
        if a["scope"]["scope_id"] == "scope_29":
            a["allocation_usd"] = 90
    r["allocations_json"] = json.dumps(allocs, separators=(",", ":"))
    r["unallocated_budget_usd"] = "35"
    return r


def _t9_bad_video_segment(row: dict[str, str]) -> dict[str, str]:
    # case_01: change video reference to 00:05-00:06 (no segment exists)
    def mut(crs: list) -> None:
        crs[0]["reference"] = "00:05-00:06"
    return _edit_json(row, "creative_recommendations_json", mut)


def _t10_missing_test_price_fields(row: dict[str, str]) -> dict[str, str]:
    # case_636: delete estimated_cost_usd and fits_budget from proposed comparison
    def mut(cmps: list) -> None:
        cmps[0].pop("estimated_cost_usd", None)
        cmps[0].pop("fits_budget", None)
    return _edit_json(row, "comparisons_json", mut)


PLANTED_TESTS: list[PlantedTestCase] = [
    PlantedTestCase(1, "Add $20 to allocation without updating unallocated", "case_12", "D1", _t1_budget_mismatch),
    PlantedTestCase(2, "Push scope_29 total above max_spend_usd ($125 > $110)", "case_01", "D3", _t2_scope_cap_exceeded),
    PlantedTestCase(3, "case_01 Boston ad_12 at $70 vs $55 limit (unalloc=0)", "case_01", "D4", _t3_ad_limit_exceeded),
    PlantedTestCase(4, "case_02 fund ineligible scope_35 (unalloc=0)", "case_02", "D2", _t4_ineligible_scope),
    PlantedTestCase(5, "case_01 fund ad_13@scope_110 (12% > 10%, unalloc=0)", "case_01", "D6", _t5_failing_secondary_funded),
    PlantedTestCase(6, "case_01 cite secondary-report_05 after as_of", "case_01", "E3", _t6_post_cutoff_citation),
    PlantedTestCase(7, "case_02 bump secondary value by +10%", "case_02", "R1", _t7_corrupted_metric_value),
    PlantedTestCase(8, "case_01 move $20 from allocation back to unallocated", "case_01", "D7", _t8_suboptimal_unallocated),
    PlantedTestCase(9, "case_01 video reference 00:05-00:06 missing segment", "case_01", "R7", _t9_bad_video_segment),
    PlantedTestCase(10, "case_636 delete estimated_cost_usd and fits_budget", "case_636", "R6", _t10_missing_test_price_fields),
]


def run_planted_error_suite(bundle: DatasetBundle, gold_table: OutputTable) -> tuple[bool, list[str]]:
    """Run all 10 planted-error tests plus unmodified gold baseline check."""
    lines: list[str] = []
    all_ok = True

    # 1. Verify unmodified gold baseline has 0 FAILs
    _, base_evals = evaluate_dataset(bundle, gold_table, max_stage=8)
    base_fails = [ev for ev in base_evals if ev.verdict == "FAIL"]
    if base_fails:
        all_ok = False
        lines.append(f"BASELINE FAIL: {len(base_fails)} unmodified gold rows failed: {[e.case_id for e in base_fails]}")
    else:
        lines.append(f"BASELINE OK: 0 FAIL across {len(base_evals)} unmodified gold rows")

    # 2. Run each of the 10 isolated planted tests
    for pt in PLANTED_TESTS:
        damaged_row = pt.mutator(gold_table.rows_by_case_id[pt.base_case_id][0])
        patched_rows = [
            damaged_row if r["case_id"] == pt.base_case_id else r
            for r in gold_table.rows
        ]
        patched_by_cid = dict(gold_table.rows_by_case_id)
        patched_by_cid[pt.base_case_id] = [damaged_row]
        patched_table = OutputTable(
            header=gold_table.header,
            rows=patched_rows,
            rows_by_case_id=patched_by_cid,
        )
        _, evals = evaluate_dataset(bundle, patched_table, max_stage=8)
        ev = next(e for e in evals if e.case_id == pt.base_case_id)
        fail_codes = [r.code for r in ev.results if r.severity == "FAIL"]
        flag_codes = [r.code for r in ev.results if r.severity == "FLAG"]
        isolated = (ev.verdict == "FAIL") and (fail_codes == [pt.expected_fail_code])
        if not isolated:
            all_ok = False
        status = "PASS" if isolated else "FAIL"
        lines.append(
            f"  Test {pt.test_id:2d} [{status}] ({pt.base_case_id} -> expect [{pt.expected_fail_code}]): "
            f"got FAIL={fail_codes}, FLAG={flag_codes} | {pt.name}"
        )
        if not isolated:
            lines.append(f"      Reason: {ev.summary_reason}")

    return all_ok, lines
