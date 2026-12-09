"""Stage 6: Output CSV formatting and bundle-only writer (OUT-01..03)."""

from __future__ import annotations

import csv
import json
from fractions import Fraction
from pathlib import Path
from typing import Any, Optional

OUTPUT_HEADER = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]


def out_01_format_number(val: Optional[Fraction | int | float]) -> Optional[int | float]:
    """OUT-01: Round numeric values to 2 decimal places; preserve int when exact whole number."""
    if val is None:
        return None
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    if isinstance(val, Fraction):
        if val.denominator == 1:
            return int(val.numerator)
        rounded = round(float(val), 2)
        return int(rounded) if rounded.is_integer() and val == int(rounded) else rounded
    rounded = round(float(val), 2)
    return int(rounded) if rounded.is_integer() and val == int(rounded) else rounded


def _compact_json(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def out_02_build_decision_metrics(facts_bundle: dict[str, Any]) -> list[dict[str, Any]]:
    """OUT-02: Build decision_metrics_json strictly from facts_bundle candidates."""
    metrics_list: list[dict[str, Any]] = []
    for cand in facts_bundle["candidates"]:
        p = cand["primary"]
        s = cand["secondary"]
        sec_obj: dict[str, Any] = {
            "name": s["name"],
            "value": s["value"],
            "unit": s["unit"],
            "status": s["status"],
            "operator": s["operator"],
            "limit": s["limit"],
            "meets_limit": s["meets_limit"],
        }
        if s.get("numerator") is not None and s.get("denominator") is not None:
            sec_obj["numerator"] = s["numerator"]
            sec_obj["denominator"] = s["denominator"]

        metrics_list.append(
            {
                "ad_variant_id": cand["ad_variant_id"],
                "scope": {"scope_id": cand["scope_id"]},
                "spend_usd": cand["spend_usd"],
                "qualifying_outcomes": cand["qualifying_outcomes"],
                "primary": {
                    "name": p["name"],
                    "value": p["value"],
                    "unit": p["unit"],
                    "status": p["status"],
                },
                "secondary": sec_obj,
            }
        )
    return metrics_list


def out_03_build_evidence_and_rationale(facts_bundle: dict[str, Any]) -> tuple[list[dict[str, str]], str]:
    """OUT-03: Build evidence_refs_json and fixed-template rationale from facts_bundle only."""
    req = facts_bundle["request_summary"]
    funded = facts_bundle["funded_placements"]
    unalloc = facts_bundle["unallocated_budget_usd"]
    candidates = facts_bundle["candidates"]

    cand_by_key = {(c["scope_id"], c["ad_variant_id"]): c for c in candidates}

    parts: list[str] = [
        f"Objective: {req['objective']} with budget ${req['budget_usd']} and secondary guardrail "
        f"{req['secondary_metric']} {req['secondary_operator']} {req['secondary_limit_pct']}% as of {req['as_of']}."
    ]

    if funded:
        funded_strs: list[str] = []
        for f_item in funded:
            sid = f_item["scope"]["scope_id"]
            aid = f_item["ad_variant_id"]
            amt = f_item["allocation_usd"]
            c = cand_by_key[(sid, aid)]
            p_val = c["primary"]["value"]
            s_val = c["secondary"]["value"]
            funded_strs.append(
                f"{aid} in {sid} (${amt}; primary={p_val} {c['primary']['unit']}, secondary={s_val}%)"
            )
        parts.append("Funded placements: " + "; ".join(funded_strs) + ".")
    else:
        parts.append("No placements funded under current eligibility, metric, and cap constraints.")

    parts.append(f"Unallocated budget: ${unalloc}.")

    unfunded = [c for c in candidates if c["allocated_usd"] == 0]
    if unfunded:
        excl_strs = [
            f"{c['ad_variant_id']}@{c['scope_id']} ({c['unfunded_reason']})"
            for c in unfunded
        ]
        parts.append("Unfunded candidates: " + ", ".join(excl_strs) + ".")

    if facts_bundle.get("stubs_used"):
        parts.append("Stubs applied: " + "; ".join(facts_bundle["stubs_used"]) + ".")

    if facts_bundle.get("fallback_summaries"):
        parts.extend(facts_bundle["fallback_summaries"])

    if facts_bundle["ambiguities"]:
        parts.append("Ambiguities flagged: " + "; ".join(facts_bundle["ambiguities"]) + ".")

    if facts_bundle.get("llm_rationale"):
        parts.append(facts_bundle["llm_rationale"])

    return list(facts_bundle["evidence_refs"]), " ".join(parts)


def out_01_format_row(facts_bundle: dict[str, Any]) -> dict[str, Any]:
    """OUT-01..03: Format a single 8-column output.csv dict from facts_bundle."""
    allocations = facts_bundle["funded_placements"]
    unalloc = facts_bundle["unallocated_budget_usd"]
    decision_metrics = out_02_build_decision_metrics(facts_bundle)
    evidence_refs, rationale = out_03_build_evidence_and_rationale(facts_bundle)
    creative_recs = facts_bundle.get("creative_recommendations") or []
    comparisons = facts_bundle.get("comparisons") or []

    return {
        "case_id": facts_bundle["case_id"],
        "allocations_json": _compact_json(allocations),
        "unallocated_budget_usd": unalloc,
        "decision_metrics_json": _compact_json(decision_metrics),
        "creative_recommendations_json": _compact_json(creative_recs),
        "comparisons_json": _compact_json(comparisons),
        "evidence_refs_json": _compact_json(evidence_refs),
        "rationale": rationale,
    }


def write_output_csv(output_csv: str | Path, rows: list[dict[str, Any]]) -> None:
    """Write output CSV in UTF-8 with LF line endings and exact 8-column header."""
    out_path = Path(output_csv)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=OUTPUT_HEADER, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
