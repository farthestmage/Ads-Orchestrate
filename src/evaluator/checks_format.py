"""Stage 1 format and schema validator per output_json.md and problem_statement.md."""

from __future__ import annotations

import json
import math
from typing import Any

from .loader import OutputTable
from .models import CheckResult

EXPECTED_HEADER = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]

JSON_COLUMNS = [
    "allocations_json",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
]

ALLOWED_PRIMARY_UNITS = {"USD", "count", "outcomes"}
ALLOWED_SECONDARY_UNITS = {"percent"}
ALLOWED_STATUSES = {"confirmed", "pending", "unavailable", "partial_window", "projected"}
ALLOWED_COMPARISON_STATUSES = {"analyzed", "proposed"}


def check_table_header_and_coverage(
    output_table: OutputTable, expected_case_ids: list[str]
) -> list[str]:
    """Validate global CSV header order and case_id coverage."""
    errors: list[str] = []
    if output_table.header != EXPECTED_HEADER:
        errors.append(
            f"Header mismatch: expected {EXPECTED_HEADER}, got {output_table.header}"
        )
    actual_ids = [r.get("case_id", "") for r in output_table.rows]
    if len(actual_ids) != len(set(actual_ids)):
        seen: set[str] = set()
        dups = sorted({cid for cid in actual_ids if cid in seen or seen.add(cid)})
        errors.append(f"Duplicate case_id rows: {dups}")
    missing = [cid for cid in expected_case_ids if cid not in output_table.rows_by_case_id]
    extra = [cid for cid in actual_ids if cid not in set(expected_case_ids)]
    if missing:
        errors.append(f"Missing case_ids ({len(missing)}): {missing[:5]}")
    if extra:
        errors.append(f"Unexpected case_ids ({len(extra)}): {extra[:5]}")
    return errors


def _parse_json_array(raw: str, col: str) -> tuple[list[dict[str, Any]] | None, str | None]:
    try:
        parsed = json.loads(raw)
    except Exception as exc:
        return None, f"{col} invalid JSON: {exc}"
    if not isinstance(parsed, list):
        return None, f"{col} must be a JSON array, got {type(parsed).__name__}"
    for idx, item in enumerate(parsed):
        if not isinstance(item, dict):
            return None, f"{col}[{idx}] must be a JSON object, got {type(item).__name__}"
    return parsed, None


def parse_case_row(
    row: dict[str, str],
) -> tuple[dict[str, Any] | None, CheckResult]:
    """Parse and validate Format (FMT) for a single output row."""
    if "__column_count_mismatch__" in row:
        return None, CheckResult(
            code="FMT",
            pillar="FMT",
            severity="FAIL",
            reason=f"CSV row column count mismatch ({row['__column_count_mismatch__']} cols)",
        )

    errors: list[str] = []
    parsed_data: dict[str, Any] = {
        "case_id": row.get("case_id", ""),
        "rationale": row.get("rationale", ""),
    }

    raw_unalloc = row.get("unallocated_budget_usd", "")
    try:
        unalloc = float(raw_unalloc)
        if not math.isfinite(unalloc):
            errors.append("unallocated_budget_usd is not finite")
        parsed_data["unallocated_budget_usd"] = unalloc
    except (TypeError, ValueError):
        errors.append(f"unallocated_budget_usd invalid float: {raw_unalloc!r}")

    for col in JSON_COLUMNS:
        arr, err = _parse_json_array(row.get(col, ""), col)
        if err:
            errors.append(err)
        else:
            parsed_data[col] = arr

    if errors:
        return None, CheckResult(
            code="FMT",
            pillar="FMT",
            severity="FAIL",
            reason="; ".join(errors[:3]),
        )

    # Required keys and enums per output_json.md
    for idx, alloc in enumerate(parsed_data["allocations_json"]):
        if "ad_variant_id" not in alloc or not isinstance(alloc["ad_variant_id"], str):
            errors.append(f"allocations_json[{idx}] missing string ad_variant_id")
        scope = alloc.get("scope")
        if not isinstance(scope, dict) or not isinstance(scope.get("scope_id"), str):
            errors.append(f"allocations_json[{idx}] missing scope.scope_id")
        amt = alloc.get("allocation_usd")
        if isinstance(amt, bool) or not isinstance(amt, (int, float)) or not math.isfinite(amt):
            errors.append(f"allocations_json[{idx}] invalid allocation_usd: {amt!r}")

    for idx, dm in enumerate(parsed_data["decision_metrics_json"]):
        if "ad_variant_id" not in dm or not isinstance(dm["ad_variant_id"], str):
            errors.append(f"decision_metrics_json[{idx}] missing string ad_variant_id")
        scope = dm.get("scope")
        if not isinstance(scope, dict) or not isinstance(scope.get("scope_id"), str):
            errors.append(f"decision_metrics_json[{idx}] missing scope.scope_id")

        pri = dm.get("primary")
        if not isinstance(pri, dict):
            errors.append(f"decision_metrics_json[{idx}] missing primary object")
        else:
            for k in ("name", "value", "unit", "status"):
                if k not in pri:
                    errors.append(f"decision_metrics_json[{idx}].primary missing {k}")
            if pri.get("unit") not in ALLOWED_PRIMARY_UNITS:
                errors.append(
                    f"decision_metrics_json[{idx}].primary invalid unit {pri.get('unit')!r}"
                )
            if pri.get("status") not in ALLOWED_STATUSES:
                errors.append(
                    f"decision_metrics_json[{idx}].primary invalid status {pri.get('status')!r}"
                )

        sec = dm.get("secondary")
        if not isinstance(sec, dict):
            errors.append(f"decision_metrics_json[{idx}] missing secondary object")
        else:
            for k in ("name", "value", "unit", "status", "operator", "limit", "meets_limit"):
                if k not in sec:
                    errors.append(f"decision_metrics_json[{idx}].secondary missing {k}")
            if sec.get("unit") not in ALLOWED_SECONDARY_UNITS:
                errors.append(
                    f"decision_metrics_json[{idx}].secondary invalid unit {sec.get('unit')!r}"
                )
            if sec.get("status") not in ALLOWED_STATUSES:
                errors.append(
                    f"decision_metrics_json[{idx}].secondary invalid status {sec.get('status')!r}"
                )

    for idx, cr in enumerate(parsed_data["creative_recommendations_json"]):
        if "ad_variant_id" not in cr or (
            cr["ad_variant_id"] is not None and not isinstance(cr["ad_variant_id"], str)
        ):
            errors.append(f"creative_recommendations_json[{idx}] invalid ad_variant_id")
        if not isinstance(cr.get("element"), str) or not cr["element"].strip():
            errors.append(f"creative_recommendations_json[{idx}] missing element")
        if not isinstance(cr.get("proposed_change"), str) or not cr["proposed_change"].strip():
            errors.append(f"creative_recommendations_json[{idx}] missing proposed_change")

    for idx, cmp_obj in enumerate(parsed_data["comparisons_json"]):
        status = cmp_obj.get("status")
        if status not in ALLOWED_COMPARISON_STATUSES:
            errors.append(f"comparisons_json[{idx}] invalid status {status!r}")
        if "comparison_id" not in cmp_obj:
            errors.append(f"comparisons_json[{idx}] missing comparison_id")
        for list_key in ("arms", "varied", "held_fixed"):
            val = cmp_obj.get(list_key)
            if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                errors.append(f"comparisons_json[{idx}] {list_key} must be list[str]")
        if status == "analyzed" and not isinstance(cmp_obj.get("finding"), str):
            errors.append(f"comparisons_json[{idx}] analyzed comparison missing finding")
        if status == "proposed" and not isinstance(cmp_obj.get("decision_rule"), str):
            errors.append(f"comparisons_json[{idx}] proposed comparison missing decision_rule")

    for idx, ev in enumerate(parsed_data["evidence_refs_json"]):
        if not isinstance(ev.get("source_id"), str) or not ev["source_id"].strip():
            errors.append(f"evidence_refs_json[{idx}] missing source_id")
        if not isinstance(ev.get("detail"), str) or not ev["detail"].strip():
            errors.append(f"evidence_refs_json[{idx}] missing detail")

    if not isinstance(parsed_data["rationale"], str) or not parsed_data["rationale"].strip():
        errors.append("rationale is empty")

    if errors:
        return parsed_data, CheckResult(
            code="FMT",
            pillar="FMT",
            severity="FAIL",
            reason="; ".join(errors[:3]),
            details={"all_errors": errors},
        )

    return parsed_data, CheckResult(
        code="FMT",
        pillar="FMT",
        severity="PASS",
        reason="Format and JSON schema valid",
    )
