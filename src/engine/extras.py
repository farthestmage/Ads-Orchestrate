"""Phase 2b deterministic extra analyses (EXT-01..EXT-14) with exact Fraction arithmetic.

Zero LLM calls. Every function is named by its rulebook Rule ID and returns
structured numbers, record IDs, flags, evidence IDs used, and a one-line
generic fallback sentence.
"""

from __future__ import annotations

import math
import re
from datetime import date, timedelta
from fractions import Fraction
from typing import Any, Optional

from .candidates import pool_01_check_multi_delivery_pooling
from .loader import DatasetStore
from .metrics import (
    met_01_compute_primary,
    met_02_compute_secondary,
    met_03_primary_status,
    met_03_secondary_status_for_rows,
)
from .templates import classify_measurement_definition
from .visibility import vis_03_latest_outcome_report, vis_03_latest_report
from .writer import out_01_format_number

_MONTH_NUM = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}

_WORD_NUM = {
    "zero": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "fourteen": 14,
}


def _parse_month_day(month_str: str, day_str: str, ref_iso: str, year_str: Optional[str] = None) -> str:
    """Resolve 'Month Day[, Year]' against ref_iso YYYY-MM-DD."""
    m = _MONTH_NUM[month_str.lower()]
    d = int(day_str)
    if year_str:
        return date(int(year_str), m, d).isoformat()
    ref_d = date.fromisoformat(ref_iso)
    yr = ref_d.year
    # Handle Dec -> Jan year wrap if month is far earlier than ref month
    if m < ref_d.month - 6:
        yr += 1
    elif m > ref_d.month + 6:
        yr -= 1
    return date(yr, m, d).isoformat()


def _parse_int_or_word(token: str) -> Optional[int]:
    tl = token.strip().lower()
    if tl.isdigit():
        return int(tl)
    return _WORD_NUM.get(tl)


def _extract_test_focus(question: str) -> Optional[str]:
    """EXT-05: Extract the stated varied focus from question text, or None if unspecified."""
    q = question or ""
    # 1. Explicit quoted draft creative question
    m_draft = re.search(r"The draft creative question is\s*[‘'\"]?([^’'\"]+\??)[’'\"]", q, re.I)
    if m_draft:
        return m_draft.group(1).strip()

    # 2. Specific focus phrasing in question templates
    focus_patterns = [
        (r"test whether ([^.?]+)", 1),
        (r"recommend a ([a-z0-9-]+) A/B test(?: for (?:the )?([^.?]+))?", 0),
        (r"propose (?:a|one) (?:single )?([a-z0-9-]+(?:\s+[a-z0-9-]+){0,3}) test", 1),
        (r"sketch the two-arm ([a-z0-9-]+(?:\s+[a-z0-9-]+){0,2}) test", 1),
        (r"Draft a controlled test of ([^.,?]+)", 1),
        (r"buy the ([a-z0-9-]+(?:\s+[a-z0-9-]+){0,3}) test", 1),
        (r"run a meaningful ([a-z0-9-]+(?:\s+[a-z0-9-]+){0,2}) test", 1),
        (r"a first line aimed at ([^.?]+)", 1),
        (r"put (?:the )?([^.?]+?) earlier in (?:the )?([^.?]+)", 0),
        (r"try (?:an|a) ([^.?]+?) to ([^.?]+)", 0),
        (r"suggest one ([a-z0-9-]+(?:\s+[a-z0-9-]+){0,2}) change", 1),
        (r"whether leading with ([^.?]+) helps", 1),
        (r"whether a ([^.?]+) helps", 1),
        (r"isolate the ([^.?]+)", 1),
        (r"preserves the ([^.?]+)", 1),
        (r"keeps the ([^.?]+)", 1),
    ]
    for pat, grp in focus_patterns:
        m = re.search(pat, q, re.I)
        if m:
            txt = m.group(grp).strip(" .,")
            if txt and txt.lower() not in ("useful", "clean", "controlled", "meaningful", "follow-up", "next"):
                return txt

    # Generic test prompts without a specific varied element
    return None


def _extract_test_target_context(
    question: str,
    funded_placements: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
) -> tuple[Optional[str], Optional[str]]:
    """Infer target ad_id and region for proposed test when stated or from top funded placement."""
    ad_m = re.search(r"\b(ad_\d+)\b", question or "")
    target_ad = ad_m.group(1) if ad_m else None
    if target_ad is None and funded_placements:
        target_ad = funded_placements[0]["ad_variant_id"]
    elif target_ad is None and candidates:
        target_ad = candidates[0]["ad_variant_id"]

    target_region: Optional[str] = None
    for c in candidates:
        reg = c.get("region")
        if reg and re.search(r"(?<!\w)" + re.escape(reg) + r"(?!\w)", question or "", re.I):
            target_region = reg
            break
    if target_region is None and funded_placements:
        f_sid = funded_placements[0]["scope"]["scope_id"]
        for c in candidates:
            if c["scope_id"] == f_sid:
                target_region = c.get("region")
                break
    return target_ad, target_region


def _parse_single_slot_pricing(
    question: str,
    active_limits: list[dict[str, Any]],
) -> Optional[dict[str, Any]]:
    """Parse single-slot per-arm pricing + setup fee from question or active ad_limits.reason."""
    sources: list[tuple[str, str]] = [("question", question or "")]
    for lim in active_limits:
        sources.append((lim["limit_id"], lim.get("reason") or ""))

    arm_cost: Optional[Fraction] = None
    one_time_fee: Fraction = Fraction(0)
    num_arms = 2
    evidence_ids: list[str] = []

    for src_id, text in sources:
        if not text:
            continue
        # Skip block-mode quotes ("not a per-arm test fee")
        if "not a per-arm test fee" in text.lower():
            continue

        m_arm = re.search(
            r"(?:\$(\d+(?:\.\d+)?)[\s-]+(?:of\s+media\s+)?(?:for\s+each\s+arm|per[\s-]+arm)|"
            r"(?:agreed\s+media\s+floor\s+is|media\s+is)\s+\$(\d+(?:\.\d+)?)[\s-]+(?:for\s+each\s+arm|per[\s-]+arm))",
            text,
            re.I,
        )
        if m_arm:
            raw_val = m_arm.group(1) or m_arm.group(2)
            arm_cost = Fraction(raw_val)
            if src_id not in evidence_ids:
                evidence_ids.append(src_id)

        m_fee = re.search(
            r"(?:one-time\s+\$(\d+(?:\.\d+)?)\s+setup\s+fee|"
            r"setup\s+(?:is|fee\s+is)\s+\$(\d+(?:\.\d+)?)\s+once)",
            text,
            re.I,
        )
        if m_fee:
            raw_fee = m_fee.group(1) or m_fee.group(2)
            one_time_fee = Fraction(raw_fee)
            if src_id not in evidence_ids:
                evidence_ids.append(src_id)
        elif re.search(r"no\s+setup\s+charge", text, re.I):
            one_time_fee = Fraction(0)
            if src_id not in evidence_ids:
                evidence_ids.append(src_id)

    if arm_cost is None:
        return None

    est_cost = Fraction(num_arms) * arm_cost + one_time_fee
    return {
        "pricing_mode": "per_arm",
        "num_arms": num_arms,
        "arm_cost_usd": arm_cost,
        "one_time_fee_usd": one_time_fee,
        "estimated_cost_usd": est_cost,
        "evidence_ids": evidence_ids,
    }


def _parse_multi_slot_quotes(
    active_limits: list[dict[str, Any]],
    as_of: str,
    default_window_days: Optional[int],
) -> Optional[dict[str, Any]]:
    """Parse mutually exclusive total-price slots (e.g., Standard / Accelerated in case_433, case_459)."""
    for lim in active_limits:
        reason = lim.get("reason") or ""
        if "Standard costs $" not in reason and "Accelerated costs $" not in reason:
            continue

        start_date = as_of
        m_start = re.search(
            r"\bStart\s+([A-Z][a-z]+)\s+(\d{1,2})(?:,\s*(\d{4}))?",
            reason,
        )
        if m_start:
            start_date = _parse_month_day(m_start.group(1), m_start.group(2), as_of, m_start.group(3))

        review_days = default_window_days
        m_rev = re.search(r"allow\s+([a-z0-9]+)\s+(?:more\s+)?days?\s+after\s+delivery", reason, re.I)
        if m_rev:
            parsed = _parse_int_or_word(m_rev.group(1))
            if parsed is not None:
                review_days = parsed

        slots: list[dict[str, Any]] = []
        m_std = re.search(
            r"Standard\s+costs\s+\$(\d+(?:\.\d+)?)\s+total,\s*needs\s+(\d+)\s+assigned\s+users\s+per\s+arm,\s*"
            r"has\s+(\d+)\s+available\s+per\s+arm\s+in\s+total,\s*and\s+delivers\s+(\d+)\s+per\s+arm\s+per\s+day",
            reason,
            re.I,
        )
        if m_std:
            slots.append(
                {
                    "slot_name": "Standard",
                    "total_cost_usd": Fraction(m_std.group(1)),
                    "needed_per_arm": int(m_std.group(2)),
                    "available_per_arm": int(m_std.group(3)),
                    "daily_rate_per_arm": int(m_std.group(4)),
                }
            )

        m_acc = re.search(
            r"Accelerated\s+costs\s+\$(\d+(?:\.\d+)?)\s+total,\s*needs\s+(\d+)\s+per\s+arm,\s*"
            r"can\s+deliver\s+(\d+)\s+per\s+arm\s+per\s+day,\s*and\s+has\s+(\d+)\s+approved\s+unique\s+users\s+per\s+arm\s+in\s+total",
            reason,
            re.I,
        )
        if m_acc:
            slots.append(
                {
                    "slot_name": "Accelerated",
                    "total_cost_usd": Fraction(m_acc.group(1)),
                    "needed_per_arm": int(m_acc.group(2)),
                    "daily_rate_per_arm": int(m_acc.group(3)),
                    "available_per_arm": int(m_acc.group(4)),
                }
            )

        if slots:
            return {
                "limit_id": lim["limit_id"],
                "start_date": start_date,
                "reporting_lag_days": review_days,
                "slots": slots,
            }
    return None


def _parse_single_slot_timing(
    question: str,
    active_limits: list[dict[str, Any]],
    as_of: str,
    decision_deadline: str,
    default_window_days: Optional[int],
) -> Optional[dict[str, Any]]:
    """EXT-06: Parse single-slot timing and target result deadline from question and active ad_limits."""
    target_date: Optional[str] = None
    target_evidence: list[str] = []

    q = question or ""
    m_iso = re.search(r"(?:by|before|on)\s+(\d{4}-\d{2}-\d{2})\b", q, re.I)
    m_txt = re.search(
        r"(?:(?:by|before|on)\s+(?:the\s+)?|the\s+)([A-Z][a-z]+)\s+(\d{1,2})(?:,\s*(\d{4}))?(?:\s+(?:result|readout|review|deadline))?",
        q,
    )
    if m_iso:
        target_date = m_iso.group(1)
        target_evidence.append("question")
    elif m_txt:
        target_date = _parse_month_day(m_txt.group(1), m_txt.group(2), as_of, m_txt.group(3))
        target_evidence.append("question")
    elif re.search(r"by\s+that\s+review", q, re.I) and decision_deadline:
        target_date = decision_deadline
        target_evidence.append("decision_deadline")

    # Parse delivery/lag parameters from active ad_limits.reason
    start_date = as_of
    needed_per_arm: Optional[int] = None
    available_per_arm: Optional[int] = None
    daily_rate_per_arm: Optional[int] = None
    reporting_lag_days: Optional[int] = default_window_days
    lag_source = "secondary_reports.window_days" if default_window_days is not None else None
    lim_ids: list[str] = []

    for lim in active_limits:
        reason = lim.get("reason") or ""
        if not reason:
            continue
        matched_lim = False

        m_slot_date = re.search(r"test\s+slot\s+is\s+([A-Z][a-z]+)\s+(\d{1,2})(?:,\s*(\d{4}))?", reason)
        if m_slot_date:
            start_date = _parse_month_day(m_slot_date.group(1), m_slot_date.group(2), as_of, m_slot_date.group(3))
            matched_lim = True

        m_begins = re.search(r"(?:clearance|overlay|slot)\s+(?:for\s+[^.]+\s+)?begins\s+(\d{4}-\d{2}-\d{2})", reason, re.I)
        if m_begins:
            start_date = m_begins.group(1)
            matched_lim = True

        m_cap1 = re.search(
            r"must\s+book\s+(\d+)\s+distinct\s+eligible\s+recipients,\s*with\s+(\d+)\s+available\s+per\s+arm\s+in\s+total\s+and\s+(\d+)\s+assigned\s+per\s+arm\s+per\s+day",
            reason,
            re.I,
        )
        if m_cap1:
            needed_per_arm = int(m_cap1.group(1))
            available_per_arm = int(m_cap1.group(2))
            daily_rate_per_arm = int(m_cap1.group(3))
            matched_lim = True

        m_cap2 = re.search(
            r"(?:slot\s+)?takes\s+(\d+)\s+unique\s+eligible\s+people\s+per\s+arm,\s*with\s+(\d+)\s+available\s+per\s+arm\s+and\s+room\s+to\s+assign\s+(\d+)\s+per\s+arm\s+each\s+day",
            reason,
            re.I,
        )
        if m_cap2:
            needed_per_arm = int(m_cap2.group(1))
            available_per_arm = int(m_cap2.group(2))
            daily_rate_per_arm = int(m_cap2.group(3))
            matched_lim = True

        m_lag = re.search(r"allow\s+([a-z0-9]+)\s+(?:more\s+)?days?\s+after\s+delivery", reason, re.I)
        if m_lag:
            parsed = _parse_int_or_word(m_lag.group(1))
            if parsed is not None:
                reporting_lag_days = parsed
                lag_source = lim["limit_id"]
                matched_lim = True

        if matched_lim:
            lim_ids.append(lim["limit_id"])

    if target_date is None and needed_per_arm is None:
        return None

    return {
        "target_date": target_date,
        "start_date": start_date,
        "needed_per_arm": needed_per_arm,
        "available_per_arm": available_per_arm,
        "daily_rate_per_arm": daily_rate_per_arm,
        "reporting_lag_days": reporting_lag_days,
        "lag_source": lag_source,
        "evidence_ids": lim_ids + target_evidence,
    }


def _evaluate_slot_timing(
    start_date: str,
    needed_per_arm: int,
    available_per_arm: int,
    daily_rate_per_arm: int,
    reporting_lag_days: int,
    target_date: Optional[str],
) -> dict[str, Any]:
    """Compute exact delivery_days, result_date, capacity check, and deadline fit."""
    delivery_days = math.ceil(needed_per_arm / daily_rate_per_arm)
    total_days = delivery_days + reporting_lag_days
    result_date = (date.fromisoformat(start_date) + timedelta(days=total_days)).isoformat()
    fits_capacity = needed_per_arm <= available_per_arm
    fits_deadline = fits_capacity and (target_date is None or result_date <= target_date)
    return {
        "delivery_days": delivery_days,
        "reporting_lag_days": reporting_lag_days,
        "result_date": result_date,
        "fits_capacity": fits_capacity,
        "fits_deadline": fits_deadline,
    }


def ext_06_analyze_test_feasibility(
    request_ctx: dict[str, Any],
    unallocated_budget_usd: Fraction,
    active_limits: list[dict[str, Any]],
    evaluated_candidates: list[dict[str, Any]],
    switch_bundle: dict[str, Any],
) -> Optional[dict[str, Any]]:
    """EXT-06: Compute test cost, available budget, budget fit, and deadline feasibility."""
    question = request_ctx.get("question") or ""
    as_of = request_ctx["as_of"]
    decision_deadline = request_ctx.get("decision_deadline") or ""
    rules_triggered = set(switch_bundle.get("rules_triggered", []))

    # Collect default secondary window_days fallback from visible candidate secondary reports
    win_days_list = [
        int(s["window_days"])
        for c in evaluated_candidates
        for s in c.get("secondary_reports", [])
        if s.get("window_days") is not None
    ]
    default_window_days = max(win_days_list) if win_days_list else None

    available_frac = unallocated_budget_usd
    evidence_ids: list[str] = [request_ctx["case_id"]]

    # 1. Check multi-slot mutually exclusive quotes (e.g., case_433, case_459)
    multi = _parse_multi_slot_quotes(active_limits, as_of, default_window_days)
    if multi is not None:
        single_timing = _parse_single_slot_timing(
            question, active_limits, as_of, decision_deadline, default_window_days
        )
        target_date = (single_timing or {}).get("target_date") or (decision_deadline or None)
        lag_days = multi["reporting_lag_days"] if multi["reporting_lag_days"] is not None else (default_window_days or 0)
        start_date = multi["start_date"]

        evaluated_slots: list[dict[str, Any]] = []
        for s in multi["slots"]:
            t_eval = _evaluate_slot_timing(
                start_date=start_date,
                needed_per_arm=s["needed_per_arm"],
                available_per_arm=s["available_per_arm"],
                daily_rate_per_arm=s["daily_rate_per_arm"],
                reporting_lag_days=lag_days,
                target_date=target_date,
            )
            fits_budget = available_frac >= s["total_cost_usd"]
            evaluated_slots.append(
                {
                    "slot_name": s["slot_name"],
                    "estimated_cost_usd": out_01_format_number(s["total_cost_usd"]),
                    "raw_cost_usd": s["total_cost_usd"],
                    "needed_per_arm": s["needed_per_arm"],
                    "available_per_arm": s["available_per_arm"],
                    "daily_rate_per_arm": s["daily_rate_per_arm"],
                    "start_date": start_date,
                    "target_date": target_date,
                    "fits_budget": fits_budget,
                    **t_eval,
                }
            )

        feasible_slots = [
            sl for sl in evaluated_slots if sl["fits_budget"] and sl["fits_deadline"]
        ]
        if feasible_slots:
            chosen = max(feasible_slots, key=lambda sl: (sl["needed_per_arm"], -sl["raw_cost_usd"]))
        else:
            # Prefer slot meeting capacity or cheapest slot for reporting shortfall/timing block
            cap_ok = [sl for sl in evaluated_slots if sl["fits_capacity"]]
            chosen = cap_ok[0] if cap_ok else min(evaluated_slots, key=lambda sl: sl["raw_cost_usd"])

        evidence_ids.append(multi["limit_id"])
        est_num = chosen["estimated_cost_usd"]
        avail_num = out_01_format_number(available_frac)
        fallback = (
            f"Proposed test ({chosen['slot_name']} slot): estimated cost ${est_num} vs "
            f"${avail_num} unallocated (fits_budget={chosen['fits_budget']}), "
            f"result_date={chosen['result_date']} vs deadline={target_date} "
            f"(fits_deadline={chosen['fits_deadline']})."
        )
        return {
            "has_pricing": True,
            "has_deadline": target_date is not None,
            "pricing_mode": "multi_slot_total",
            "selected_slot": chosen["slot_name"],
            "estimated_cost_usd": est_num,
            "available_for_test_usd": avail_num,
            "fits_budget": chosen["fits_budget"],
            "fits_deadline": chosen["fits_deadline"],
            "start_date": start_date,
            "target_date": target_date,
            "result_date": chosen["result_date"],
            "delivery_days": chosen["delivery_days"],
            "reporting_lag_days": chosen["reporting_lag_days"],
            "needed_per_arm": chosen["needed_per_arm"],
            "available_per_arm": chosen["available_per_arm"],
            "daily_rate_per_arm": chosen["daily_rate_per_arm"],
            "slots": [
                {k: v for k, v in sl.items() if k != "raw_cost_usd"}
                for sl in evaluated_slots
            ],
            "evidence_ids_used": evidence_ids,
            "fallback_sentence": fallback,
        }

    # 2. Single-slot pricing & timing
    pricing = _parse_single_slot_pricing(question, active_limits)
    timing = _parse_single_slot_timing(
        question, active_limits, as_of, decision_deadline, default_window_days
    )

    if pricing is None and (timing is None or timing.get("needed_per_arm") is None):
        return None

    for eid in (pricing or {}).get("evidence_ids", []):
        if eid != "question" and eid not in evidence_ids:
            evidence_ids.append(eid)
    for eid in (timing or {}).get("evidence_ids", []):
        if eid not in ("question", "decision_deadline") and eid not in evidence_ids:
            evidence_ids.append(eid)

    avail_num = out_01_format_number(available_frac)
    est_cost_frac = pricing["estimated_cost_usd"] if pricing else None
    est_num = out_01_format_number(est_cost_frac) if est_cost_frac is not None else None
    fits_budget = (available_frac >= est_cost_frac) if est_cost_frac is not None else None

    result_dict: dict[str, Any] = {
        "has_pricing": pricing is not None,
        "has_deadline": False,
        "pricing_mode": (pricing or {}).get("pricing_mode"),
        "num_arms": (pricing or {}).get("num_arms", 2),
        "arm_cost_usd": out_01_format_number(pricing["arm_cost_usd"]) if pricing else None,
        "one_time_fee_usd": out_01_format_number(pricing["one_time_fee_usd"]) if pricing else None,
        "estimated_cost_usd": est_num,
        "available_for_test_usd": avail_num,
        "fits_budget": fits_budget,
        "evidence_ids_used": evidence_ids,
    }

    has_test_timing = (
        timing is not None
        and timing.get("needed_per_arm") is not None
        and timing.get("daily_rate_per_arm") is not None
        and timing.get("available_per_arm") is not None
        and timing.get("target_date") is not None
    )
    if has_test_timing and timing is not None:
        lag = timing["reporting_lag_days"] if timing["reporting_lag_days"] is not None else 0
        t_eval = _evaluate_slot_timing(
            start_date=timing["start_date"],
            needed_per_arm=timing["needed_per_arm"],
            available_per_arm=timing["available_per_arm"],
            daily_rate_per_arm=timing["daily_rate_per_arm"],
            reporting_lag_days=lag,
            target_date=timing["target_date"],
        )
        result_dict.update(
            {
                "has_deadline": True,
                "start_date": timing["start_date"],
                "target_date": timing["target_date"],
                "needed_per_arm": timing["needed_per_arm"],
                "available_per_arm": timing["available_per_arm"],
                "daily_rate_per_arm": timing["daily_rate_per_arm"],
                **t_eval,
            }
        )

    parts: list[str] = []
    if est_num is not None:
        parts.append(f"estimated cost ${est_num} vs ${avail_num} unallocated (fits_budget={fits_budget})")
    if result_dict.get("has_deadline"):
        parts.append(
            f"result_date={result_dict['result_date']} vs deadline={result_dict['target_date']} "
            f"(fits_deadline={result_dict['fits_deadline']})"
        )
    elif "EXT-06" in rules_triggered and pricing is not None:
        parts.append("no explicit test review deadline stated in request")
    result_dict["fallback_sentence"] = "Proposed test feasibility: " + "; ".join(parts) + "."
    return result_dict


def ext_05_build_proposed_test(
    request_ctx: dict[str, Any],
    funded_placements: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
    switch_bundle: dict[str, Any],
    ext_06_result: Optional[dict[str, Any]],
) -> Optional[dict[str, Any]]:
    """EXT-05: Build proposed comparison object when a future test or pricing/deadline is requested."""
    rules_triggered = set(switch_bundle.get("rules_triggered", []))
    if "EXT-05" not in rules_triggered and ext_06_result is None:
        return None

    question = request_ctx.get("question") or ""
    focus = _extract_test_focus(question)
    varied = [focus] if focus else ["llm_to_choose"]
    target_ad, target_region = _extract_test_target_context(question, funded_placements, candidates)

    ad_label = target_ad or "current creative"
    if focus:
        arms = [f"Control: current {ad_label}", f"Treatment: {ad_label} ({focus})"]
    else:
        arms = [f"Control: current {ad_label}", f"Treatment: {ad_label} variant"]

    held_fixed: list[str] = []
    if target_region:
        held_fixed.append(f"{target_region} audience")
    else:
        held_fixed.append("audience")
    held_fixed.extend(["placement", "offer", "delivery window"])
    if re.search(r"keep|preserve", question, re.I):
        if "pdf" in question.lower():
            held_fixed.append("general PDF")
        if "cta" in question.lower():
            held_fixed.append("CTA")
    else:
        held_fixed.append("CTA")
    if ext_06_result and ext_06_result.get("arm_cost_usd") is not None:
        held_fixed.append(f"media budget (${ext_06_result['arm_cost_usd']}/arm)")
    else:
        held_fixed.append("arm spend")

    objective = request_ctx["objective"]
    sec_metric = request_ctx["secondary_metric"]
    sec_op = request_ctx["secondary_operator"]
    sec_lim = out_01_format_number(request_ctx["secondary_limit_pct"])
    decision_rule = (
        f"Switch if treatment improves {objective} and {sec_metric} "
        f"remains {sec_op} {sec_lim}% after both arms settle."
    )

    proposed_obj: dict[str, Any] = {
        "status": "proposed",
        "comparison_id": None,
        "arms": arms,
        "varied": varied,
        "held_fixed": held_fixed,
        "decision_rule": decision_rule,
    }
    if ext_06_result is not None:
        if ext_06_result.get("estimated_cost_usd") is not None:
            proposed_obj["estimated_cost_usd"] = ext_06_result["estimated_cost_usd"]
            proposed_obj["available_for_test_usd"] = ext_06_result["available_for_test_usd"]
            proposed_obj["fits_budget"] = ext_06_result["fits_budget"]
        if ext_06_result.get("has_deadline"):
            proposed_obj["fits_deadline"] = ext_06_result["fits_deadline"]

    ev_ids = [request_ctx["case_id"]]
    for eid in (ext_06_result or {}).get("evidence_ids_used", []):
        if eid not in ev_ids:
            ev_ids.append(eid)

    fallback = (
        f"Proposed test: compare {', '.join(arms)} varying {varied[0]} with decision rule on "
        f"{objective} and {sec_metric} {sec_op} {sec_lim}%."
    )
    return {
        "comparison": proposed_obj,
        "target_ad_id": target_ad,
        "target_region": target_region,
        "evidence_ids_used": ev_ids,
        "fallback_sentence": fallback,
    }


def _extract_ab_varied(arm_rows_by_id: dict[str, list[dict[str, Any]]], arm_ads: list[dict[str, Any]]) -> list[str]:
    """EXT-07: Extract varied creative/test elements from ab_tests.changed_element."""
    all_text = " ".join((r.get("changed_element") or "") for rows in arm_rows_by_id.values() for r in rows)
    tl = all_text.lower()
    varied: list[str] = []

    def _add(label: str) -> None:
        if label not in varied:
            varied.append(label)

    if "attachment changed from video to text only" in tl:
        _add("video attached versus text only")
    if "cup composition" in tl and "featured flavor" in tl:
        _add("flavor")
        _add("composition")
    if "language" in tl or "written in different languages" in tl or "from english to" in tl:
        _add("copy language")
    if "added an opening line" in tl or "caption adds" in tl:
        _add("opening line")
    if "cta difference" in tl or "cta changed" in tl:
        _add("CTA")
    if "advertised pdf edition" in tl:
        _add("advertised PDF edition")
    if "destination" in tl and "changed" in tl and "destination" not in " ".join(varied).lower():
        if "pdf edition and destination" in tl:
            _add("destination")
    if "changed the presentation" in tl:
        _add("presentation")

    # Cross-check ad catalog CTA/media differences if varied is still empty
    if not varied and len(arm_ads) >= 2:
        ctas = {(a.get("cta") or "").strip() for a in arm_ads}
        medias = {(a.get("media_path") or "").strip() for a in arm_ads}
        copies = {(a.get("ad_copy") or "").strip() for a in arm_ads}
        if len(medias) > 1:
            _add("media asset")
        if len(ctas) > 1:
            _add("CTA")
        if len(copies) > 1 and "opening line" not in varied and "copy language" not in varied:
            _add("ad copy")

    return varied if varied else ["full creative variant"]


def _extract_ab_held_fixed(arm_rows_by_id: dict[str, list[dict[str, Any]]]) -> list[str]:
    """EXT-07: Parse held_fixed list from ab_tests.held_fixed."""
    for rows in arm_rows_by_id.values():
        for r in rows:
            hf = (r.get("held_fixed") or "").strip()
            if not hf:
                continue
            m = re.search(
                r"(?:Both arms shared|Across the arms, the test kept|Design controls and observed settings:)\s+([^.]+)",
                hf,
                re.I,
            )
            if m:
                raw = re.sub(r"\s+fixed$", "", m.group(1).strip(), flags=re.I)
                raw = re.sub(r",?\s+and\s+", ", ", raw)
                items = [p.strip() for p in raw.split(",") if p.strip()]
                if items:
                    return items
    return ["audience", "placement", "delivery window"]


def ext_07_analyze_completed_tests(
    store: DatasetStore,
    visible: dict[str, Any],
    request_ctx: dict[str, Any],
    switch_bundle: dict[str, Any],
) -> list[dict[str, Any]]:
    """EXT-07: Analyze all visible completed ab_tests records with POOL-01 pooling verdict."""
    ab_by_del = visible.get("ab_tests_by_delivery", {})
    if not ab_by_del:
        return []

    as_of = request_ctx["as_of"]
    objective = request_ctx["objective"]
    success_event = request_ctx["success_event"]
    sec_metric = request_ctx["secondary_metric"]
    sec_op = request_ctx["secondary_operator"]
    sec_lim = request_ctx["secondary_limit_pct"]
    oval = request_ctx["outcome_value_usd"]
    inc = request_ctx["incentive_cost_usd"]

    # Group visible ab_tests rows by comparison_id -> arm_id
    by_comp: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for did, rows in ab_by_del.items():
        for row in rows:
            by_comp.setdefault(row["comparison_id"], {}).setdefault(row["arm_id"], []).append(row)

    results: list[dict[str, Any]] = []
    for comp_id in sorted(by_comp):
        arms_map = by_comp[comp_id]
        arm_ids = sorted(arms_map.keys())
        arm_details: dict[str, dict[str, Any]] = {}
        arms_meeting_limit: list[str] = []
        arm_ads: list[dict[str, Any]] = []
        evidence_ids: list[str] = [comp_id]
        any_not_pooled = False
        arm_summaries: list[str] = []

        for arm_id in arm_ids:
            arm_rows = sorted(arms_map[arm_id], key=lambda r: r["delivery_id"])
            del_ids = sorted({r["delivery_id"] for r in arm_rows})
            deliveries = [
                store.delivery_by_id[did]
                for did in del_ids
                if did in store.delivery_by_id and store.delivery_by_id[did]["delivery_date"] <= as_of
            ]
            for d in deliveries:
                if d["delivery_id"] not in evidence_ids:
                    evidence_ids.append(d["delivery_id"])
                ad_r = store.ads_by_id.get(d["ad_id"])
                if ad_r is not None:
                    arm_ads.append(ad_r)

            out_rows: list[dict[str, Any]] = []
            sec_rows: list[dict[str, Any]] = []
            local_amb: list[str] = []
            for d in deliveries:
                did = d["delivery_id"]
                lo = vis_03_latest_outcome_report(
                    visible["outcomes_by_delivery"].get(did, []), success_event, did, local_amb
                )
                if lo is not None:
                    out_rows.append(lo)
                    if lo["report_id"] not in evidence_ids:
                        evidence_ids.append(lo["report_id"])
                ls = vis_03_latest_report(visible["secondaries_by_delivery"].get(did, []), "metric")
                if sec_metric in ls:
                    sec_rows.append(ls[sec_metric])
                    if ls[sec_metric]["report_id"] not in evidence_ids:
                        evidence_ids.append(ls[sec_metric]["report_id"])

            if len(deliveries) > 1:
                scope_lbl = ",".join(sorted({d["scope_id"] for d in deliveries}))
                ad_lbl = ",".join(sorted({d["ad_id"] for d in deliveries}))
                pool_safe, pool_note = pool_01_check_multi_delivery_pooling(
                    scope_lbl, ad_lbl, deliveries, out_rows, arm_rows, local_amb
                )
                pooling_verdict = "pooled" if pool_safe else "not_pooled"
                if not pool_safe:
                    any_not_pooled = True
            else:
                pool_safe, pool_note = True, None
                pooling_verdict = "single_delivery"

            cand_stub = {
                "deliveries": deliveries,
                "outcome_reports": out_rows,
                "secondary_reports": sec_rows,
                "pool_safe": pool_safe,
                "pool_note": pool_note,
            }
            p_status, outcomes, total_spend = met_03_primary_status(
                cand_stub, request_ctx, local_amb, resolved_outcome_val=oval
            )
            p_raw, p_unit = met_01_compute_primary(objective, p_status, total_spend, outcomes, oval, inc)
            s_status, sec_num, sec_den = met_03_secondary_status_for_rows(
                sec_rows, deliveries, pool_safe, pool_note, as_of
            )
            s_raw, meets_limit = met_02_compute_secondary(s_status, sec_num, sec_den, sec_op, sec_lim)
            if meets_limit is True:
                arms_meeting_limit.append(arm_id)

            p_val = out_01_format_number(p_raw)
            s_val = out_01_format_number(s_raw)
            sp_val = out_01_format_number(total_spend)

            arm_details[arm_id] = {
                "delivery_ids": [d["delivery_id"] for d in deliveries],
                "ad_ids": sorted({d["ad_id"] for d in deliveries}),
                "scope_ids": sorted({d["scope_id"] for d in deliveries}),
                "pooling_verdict": pooling_verdict,
                "pooling_reason": pool_note,
                "spend_usd": sp_val,
                "qualifying_outcomes": outcomes,
                "primary": {
                    "name": objective,
                    "value": p_val,
                    "unit": p_unit,
                    "status": p_status,
                },
                "secondary": {
                    "name": sec_metric,
                    "value": s_val,
                    "unit": "percent",
                    "status": s_status,
                    "operator": sec_op,
                    "limit": out_01_format_number(sec_lim),
                    "meets_limit": meets_limit,
                    "numerator": sec_num,
                    "denominator": sec_den,
                },
                "ambiguities": local_amb,
            }

            if p_status == "confirmed":
                p_desc = f"{p_val} {p_unit} (spend=${sp_val}, outcomes={outcomes})"
            else:
                p_desc = f"{p_status} (spend=${sp_val})"
            if s_status == "confirmed":
                s_desc = f"{s_val}% ({sec_num}/{sec_den}, meets_limit={meets_limit})"
            else:
                s_desc = f"{s_status}"
            pool_desc = f" [{pooling_verdict}: {pool_note}]" if len(deliveries) > 1 else ""
            arm_summaries.append(f"{arm_id}{pool_desc}: primary={p_desc}, secondary={s_desc}")

        varied = _extract_ab_varied(arms_map, arm_ads)
        held_fixed = _extract_ab_held_fixed(arms_map)
        is_isolated = len(varied) == 1 and not any_not_pooled
        isolation_note = "isolated single change" if is_isolated else (
            "pooling blocked on multi-delivery arm" if any_not_pooled else f"confounded multi-element change ({', '.join(varied)})"
        )
        finding = (
            f"{comp_id} ({isolation_note}): "
            + "; ".join(arm_summaries)
            + f". Arms meeting {sec_metric} {sec_op} {out_01_format_number(sec_lim)}%: "
            + (", ".join(arms_meeting_limit) if arms_meeting_limit else "none")
            + "."
        )

        analyzed_obj = {
            "status": "analyzed",
            "comparison_id": comp_id,
            "arms": arm_ids,
            "varied": varied,
            "held_fixed": held_fixed,
            "finding": finding,
        }
        results.append(
            {
                "comparison": analyzed_obj,
                "comparison_id": comp_id,
                "arms": arm_details,
                "arms_meeting_limit": arms_meeting_limit,
                "is_isolated": is_isolated,
                "any_not_pooled": any_not_pooled,
                "evidence_ids_used": evidence_ids,
                "fallback_sentence": finding,
            }
        )
    return results


def _format_ms_timestamp(ms: int) -> str:
    """Format milliseconds from start of original video as MM:SS or MM:SS.s when non-integer seconds."""
    total_tenths = round(ms / 100)
    minutes = total_tenths // 600
    rem_tenths = total_tenths % 600
    secs = rem_tenths // 10
    tenths = rem_tenths % 10
    if tenths == 0:
        return f"{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}.{tenths}"


def ext_11_analyze_video_segments(
    store: DatasetStore,
    visible: dict[str, Any],
    switch_bundle: dict[str, Any],
) -> Optional[dict[str, Any]]:
    """EXT-11: Rank video_segment_metrics by CTA clicks per playback with MM:SS-MM:SS timestamps."""
    vids_by_del = visible.get("videos_by_delivery", {})
    if not vids_by_del:
        return None

    ext11_triggered = "EXT-11" in switch_bundle.get("rules_triggered", [])
    ranked_rows: list[tuple[Fraction, int, int, str, dict[str, Any]]] = []
    evidence_ids: list[str] = []

    for did, rows in vids_by_del.items():
        d_row = store.delivery_by_id.get(did)
        if not d_row:
            continue
        ad_id = d_row["ad_id"]
        scope_id = d_row["scope_id"]
        media_path = (store.ads_by_id.get(ad_id) or {}).get("media_path")
        if did not in evidence_ids:
            evidence_ids.append(did)

        for v in rows:
            s_ms = int(v["segment_start_ms"])
            e_ms = int(v["segment_end_ms"])
            starts = int(v["playbacks_at_start"])
            ends = int(v["playbacks_at_end"]) if v.get("playbacks_at_end") is not None else None
            clicks = int(v["cta_clicks"])
            rate_frac = Fraction(clicks, starts) if starts > 0 else Fraction(0)
            per_100_frac = rate_frac * 100
            ts = f"{_format_ms_timestamp(s_ms)}-{_format_ms_timestamp(e_ms)}"
            rec_id = v["segment_report_id"]
            if rec_id not in evidence_ids:
                evidence_ids.append(rec_id)

            seg_obj = {
                "segment_report_id": rec_id,
                "delivery_id": did,
                "scope_id": scope_id,
                "ad_id": ad_id,
                "media_path": media_path,
                "segment_start_ms": s_ms,
                "segment_end_ms": e_ms,
                "timestamp_range": ts,
                "playbacks_at_start": starts,
                "playbacks_at_end": ends,
                "cta_clicks": clicks,
                "cta_clicks_per_playback": round(float(rate_frac), 6),
                "cta_clicks_per_100_playbacks": out_01_format_number(per_100_frac),
                "reported_on": v["reported_on"],
            }
            ranked_rows.append((rate_frac, clicks, -s_ms, rec_id, seg_obj))

    if not ranked_rows:
        return None

    ranked_rows.sort(key=lambda x: (-x[0], -x[1], -x[2], x[3]))
    segments = []
    for idx, (_, _, _, _, seg_obj) in enumerate(ranked_rows, start=1):
        seg_obj["rank"] = idx
        segments.append(seg_obj)

    top = segments[0]
    fallback = (
        f"Video segment analysis ({top['ad_id']} {top['delivery_id']}): top segment {top['segment_report_id']} "
        f"({top['timestamp_range']}) drew {top['cta_clicks']}/{top['playbacks_at_start']} CTA clicks "
        f"({top['cta_clicks_per_100_playbacks']} per 100 playbacks)."
    )
    creative_rec = None
    if ext11_triggered:
        creative_rec = {
            "ad_variant_id": top["ad_id"],
            "element": "video opening",
            "proposed_change": f"Test opening with segment {top['timestamp_range']} ({top['cta_clicks']}/{top['playbacks_at_start']} CTA clicks).",
            "reference": top["timestamp_range"],
            "source_id": top["segment_report_id"],
        }

    return {
        "ext_11_triggered": ext11_triggered,
        "segments": segments,
        "top_segment": top,
        "creative_recommendation": creative_rec,
        "evidence_ids_used": evidence_ids,
        "fallback_sentence": fallback,
    }


def ext_12_analyze_attribution_and_caveats(
    store: DatasetStore,
    visible: dict[str, Any],
    request_ctx: dict[str, Any],
    switch_bundle: dict[str, Any],
) -> Optional[dict[str, Any]]:
    """EXT-12: Trace reference_delivery_extract, ineligible-scope counts, and funnel vs outcome caveats."""
    question = request_ctx.get("question") or ""
    rules = set(switch_bundle.get("rules_triggered", []))
    ref_del_ids = re.findall(r"\b(delivery_\d+)\b", question)
    if "EXT-12" not in rules and not ref_del_ids:
        return None

    as_of = request_ctx["as_of"]
    success_event = request_ctx["success_event"]
    scope_by_id = {s["scope_id"]: s for s in visible.get("scopes", [])}
    evidence_ids: list[str] = []

    reference_extracts: list[dict[str, Any]] = []
    for did in dict.fromkeys(ref_del_ids):
        d_row = store.delivery_by_id.get(did)
        if not d_row or d_row["delivery_date"] > as_of:
            continue
        sid = d_row["scope_id"]
        s_row = store.case_scopes_by_id.get(sid, {})
        ad_row = store.ads_by_id.get(d_row["ad_id"], {})
        vis_outs = [o for o in store.outcome_by_delivery.get(did, []) if o["reported_on"] <= as_of]
        vis_secs = [s for s in store.secondary_by_delivery.get(did, []) if s["reported_on"] <= as_of]
        if did not in evidence_ids:
            evidence_ids.append(did)
        for o in vis_outs:
            if o["report_id"] not in evidence_ids:
                evidence_ids.append(o["report_id"])
        reference_extracts.append(
            {
                "delivery_id": did,
                "scope_id": sid,
                "scope_case_id": s_row.get("case_id"),
                "scope_eligible": s_row.get("eligible"),
                "region": s_row.get("region"),
                "ad_id": d_row["ad_id"],
                "ad_source": ad_row.get("ad_source"),
                "spend_usd": out_01_format_number(Fraction(str(d_row["spend_usd"]))),
                "outcome_reports": [
                    {
                        "report_id": o["report_id"],
                        "event": o["event"],
                        "stage": o["stage"],
                        "count": o["count"],
                        "measurement_definition": o.get("measurement_definition"),
                    }
                    for o in vis_outs
                ],
                "secondary_reports": [
                    {
                        "report_id": s["report_id"],
                        "metric": s["metric"],
                        "numerator": s["numerator"],
                        "denominator": s["denominator"],
                        "window_days": s["window_days"],
                    }
                    for s in vis_secs
                ],
            }
        )

    funnel_vs_outcome: list[dict[str, Any]] = []
    ineligible_deliveries: list[dict[str, Any]] = []
    non_qualifying_exports: list[dict[str, Any]] = []

    for d in visible.get("deliveries", []):
        did = d["delivery_id"]
        sid = d["scope_id"]
        s_row = scope_by_id.get(sid, {})
        is_elig = s_row.get("eligible") == 1
        outs = visible["outcomes_by_delivery"].get(did, [])
        funnel_rows = [o for o in outs if o.get("stage") == "funnel"]
        qual_rows = [
            o for o in outs
            if o.get("stage") == "outcome" and o.get("event") == success_event
        ]
        non_qual_rows = [
            o for o in outs
            if o.get("stage") == "outcome"
            and classify_measurement_definition(o.get("measurement_definition"))[0]
            in ("non_qualifying_or_funnel", "partial_window")
        ]
        if not is_elig and outs:
            if did not in evidence_ids:
                evidence_ids.append(did)
            ineligible_deliveries.append(
                {
                    "delivery_id": did,
                    "scope_id": sid,
                    "region": s_row.get("region"),
                    "ad_id": d["ad_id"],
                    "eligible": s_row.get("eligible"),
                    "reports": [
                        {"report_id": o["report_id"], "event": o["event"], "stage": o["stage"], "count": o["count"]}
                        for o in outs
                    ],
                }
            )
        if funnel_rows:
            if did not in evidence_ids:
                evidence_ids.append(did)
            for f_row in funnel_rows:
                if f_row["report_id"] not in evidence_ids:
                    evidence_ids.append(f_row["report_id"])
            funnel_vs_outcome.append(
                {
                    "delivery_id": did,
                    "scope_id": sid,
                    "eligible": s_row.get("eligible"),
                    "ad_id": d["ad_id"],
                    "funnel_reports": [
                        {"report_id": f["report_id"], "event": f["event"], "count": f["count"]}
                        for f in funnel_rows
                    ],
                    "qualifying_outcome_reports": [
                        {"report_id": q["report_id"], "event": q["event"], "count": q["count"]}
                        for q in qual_rows
                    ],
                }
            )
        if non_qual_rows:
            for nq in non_qual_rows:
                if nq["report_id"] not in evidence_ids:
                    evidence_ids.append(nq["report_id"])
                non_qualifying_exports.append(
                    {
                        "delivery_id": did,
                        "scope_id": sid,
                        "report_id": nq["report_id"],
                        "count": nq["count"],
                        "measurement_definition": nq.get("measurement_definition"),
                    }
                )

    summary_parts: list[str] = []
    if reference_extracts:
        r0 = reference_extracts[0]
        r0_ev = r0["outcome_reports"][0]["event"] if r0["outcome_reports"] else "none"
        r0_cnt = r0["outcome_reports"][0]["count"] if r0["outcome_reports"] else None
        summary_parts.append(
            f"reference {r0['delivery_id']} ({r0['scope_id']}, eligible={r0['scope_eligible']}, ad_source={r0['ad_source']}) "
            f"reports {r0_ev}={r0_cnt}"
        )
    if funnel_vs_outcome:
        summary_parts.append(f"{len(funnel_vs_outcome)} deliveries carry funnel vs qualifying {success_event} distinctions")
    if non_qualifying_exports:
        summary_parts.append(f"{len(non_qualifying_exports)} non-qualifying/partial exports excluded from funding")

    fallback = (
        "Attribution & measurement caveats: " + "; ".join(summary_parts) + "."
        if summary_parts
        else "Attribution & measurement caveats: verified qualifying stage=='outcome' reports against funnel/ineligible counts."
    )
    return {
        "reference_extracts": reference_extracts,
        "funnel_vs_outcome_contrasts": funnel_vs_outcome,
        "ineligible_scope_deliveries": ineligible_deliveries,
        "non_qualifying_exports": non_qualifying_exports,
        "evidence_ids_used": evidence_ids,
        "fallback_sentence": fallback,
    }


def ext_08_analyze_peer_benchmarks(
    store: DatasetStore,
    visible: dict[str, Any],
    request_ctx: dict[str, Any],
    switch_bundle: dict[str, Any],
) -> Optional[dict[str, Any]]:
    """EXT-08: Evaluate peer/reference benchmark comparability across goal, audience, window, and measurement_definition."""
    rules = set(switch_bundle.get("rules_triggered", []))
    if "EXT-08" not in rules:
        return None

    question = request_ctx.get("question") or ""
    as_of = request_ctx["as_of"]
    campaign_id = request_ctx["campaign_id"]
    success_event = request_ctx["success_event"]
    sec_metric = request_ctx["secondary_metric"]

    eligible_scopes = [s for s in visible.get("scopes", []) if s.get("eligible") == 1]
    client_regions = {str(s.get("region") or "").strip().lower() for s in eligible_scopes}
    client_audiences = {str(s.get("audience") or "").strip().lower() for s in eligible_scopes}
    client_windows = {
        int(sr["window_days"])
        for rows in visible.get("secondaries_by_delivery", {}).values()
        for sr in rows
        if sr.get("window_days") is not None
    }
    client_mdefs = {
        (o.get("measurement_definition") or "").strip()
        for rows in visible.get("outcomes_by_delivery", {}).values()
        for o in rows
        if o.get("stage") == "outcome" and o.get("event") == success_event
    }

    # Gather referenced delivery IDs and campaign peer deliveries
    candidate_del_ids: list[str] = list(dict.fromkeys(re.findall(r"\b(delivery_\d+)\b", question)))
    camp_peer_ads = [a for a in store.ads_by_campaign.get(campaign_id, []) if a.get("ad_source") == "peer"]
    peer_ad_ids = {a["ad_id"] for a in camp_peer_ads}
    if peer_ad_ids:
        for sid, s_row in store.case_scopes_by_id.items():
            if s_row.get("case_id") is None:
                for d in store.delivery_by_scope.get(sid, []):
                    if d["ad_id"] in peer_ad_ids and d["delivery_id"] not in candidate_del_ids:
                        candidate_del_ids.append(d["delivery_id"])

    records: list[dict[str, Any]] = []
    evidence_ids: list[str] = []

    for did in candidate_del_ids:
        d_row = store.delivery_by_id.get(did)
        if not d_row or d_row["delivery_date"] > as_of:
            continue
        ad_row = store.ads_by_id.get(d_row["ad_id"], {})
        s_row = store.case_scopes_by_id.get(d_row["scope_id"], {})
        is_peer = ad_row.get("ad_source") == "peer" or s_row.get("case_id") is None

        vis_outs = [o for o in store.outcome_by_delivery.get(did, []) if o["reported_on"] <= as_of]
        vis_secs = [s for s in store.secondary_by_delivery.get(did, []) if s["reported_on"] <= as_of]
        if did not in evidence_ids:
            evidence_ids.append(did)
        for o in vis_outs:
            if o["report_id"] not in evidence_ids:
                evidence_ids.append(o["report_id"])
        for s in vis_secs:
            if s["report_id"] not in evidence_ids:
                evidence_ids.append(s["report_id"])

        qual_out = next(
            (o for o in vis_outs if o.get("stage") == "outcome" and o.get("event") == success_event),
            None,
        )
        sec_row = next((s for s in vis_secs if s.get("metric") == sec_metric), None)

        reasons: list[str] = []
        goal_ok = qual_out is not None
        if not goal_ok:
            ev_list = [f"{o['event']}({o['stage']})" for o in vis_outs]
            reasons.append(f"goal mismatch: benchmark reports {ev_list}, client success_event is {success_event}")

        p_reg = str(s_row.get("region") or "").strip().lower()
        p_aud = str(s_row.get("audience") or "").strip().lower()
        aud_ok = (p_reg in client_regions or p_aud in client_audiences) if (p_reg or p_aud) else False
        if not aud_ok:
            reasons.append(f"audience/market mismatch: {s_row.get('region')} / {s_row.get('audience')}")

        p_win = int(sec_row["window_days"]) if (sec_row and sec_row.get("window_days") is not None) else None
        win_ok = bool(p_win is not None and p_win in client_windows)
        if not win_ok:
            reasons.append(f"window mismatch: benchmark window_days={p_win}, client={sorted(client_windows)}")

        p_mdef = (qual_out.get("measurement_definition") or "").strip() if qual_out else ""
        mdef_cat, _ = classify_measurement_definition(p_mdef or None)
        mdef_ok = (
            goal_ok
            and mdef_cat == "confirmed_outcome"
            and "48 hours" not in p_mdef.lower()
            and "peer" not in p_mdef.lower()
            and (not client_mdefs or p_mdef in client_mdefs or not p_mdef)
        )
        if not mdef_ok:
            reasons.append(f"measurement_definition mismatch: '{p_mdef or 'none'}'")

        comparable = goal_ok and aud_ok and win_ok and mdef_ok
        records.append(
            {
                "delivery_id": did,
                "scope_id": d_row["scope_id"],
                "ad_id": d_row["ad_id"],
                "brand": ad_row.get("brand"),
                "ad_source": ad_row.get("ad_source"),
                "is_peer": is_peer,
                "spend_usd": out_01_format_number(Fraction(str(d_row["spend_usd"]))),
                "outcome_counts": [
                    {"report_id": o["report_id"], "event": o["event"], "stage": o["stage"], "count": o["count"]}
                    for o in vis_outs
                ],
                "secondary_counts": [
                    {"report_id": s["report_id"], "metric": s["metric"], "numerator": s["numerator"], "denominator": s["denominator"], "window_days": s["window_days"]}
                    for s in vis_secs
                ],
                "checks": {
                    "goal": goal_ok,
                    "audience": aud_ok,
                    "window": win_ok,
                    "measurement_definition": mdef_ok,
                },
                "comparable": comparable,
                "reasons": reasons if reasons else ["all four comparability checks match"],
            }
        )

    any_comp = any(r["comparable"] for r in records)
    if records:
        r0 = records[0]
        fallback = (
            f"Benchmark comparability ({r0['delivery_id']}, {r0['brand'] or r0['ad_id']}): "
            f"comparable={r0['comparable']} ({'; '.join(r0['reasons'])})."
        )
    else:
        fallback = "Benchmark comparability: no matching visible peer or reference benchmark delivery found by as_of."

    return {
        "records": records,
        "any_comparable": any_comp,
        "evidence_ids_used": evidence_ids,
        "fallback_sentence": fallback,
    }


def ext_01_analyze_tolerance(
    annotated_candidates: list[dict[str, Any]],
    request_ctx: dict[str, Any],
    switch_bundle: dict[str, Any],
) -> Optional[dict[str, Any]]:
    """EXT-01: Compute exact failure tolerance, +1 stress test, and margin cushion when triggered."""
    if "EXT-01" not in switch_bundle.get("rules_triggered", []):
        return None

    op = request_ctx["secondary_operator"]
    limit_pct: Fraction = request_ctx["secondary_limit_pct"]
    items: list[dict[str, Any]] = []
    evidence_ids: list[str] = []

    for c in annotated_candidates:
        sec = c.get("secondary") or {}
        if sec.get("status") != "confirmed" or not sec.get("denominator"):
            continue
        num = int(sec["numerator"])
        den = int(sec["denominator"])
        for sr in c.get("secondary_reports", []):
            if sr["report_id"] not in evidence_ids:
                evidence_ids.append(sr["report_id"])

        rate_frac = Fraction(num * 100, den)
        if op == "<=":
            max_tol = int((limit_pct * Fraction(den)) // Fraction(100))
            add_tol = max_tol - num
            plus_1_frac = Fraction((num + 1) * 100, den)
            plus_1_ok = Fraction((num + 1) * 100) <= limit_pct * Fraction(den)
            cushion = limit_pct - rate_frac
            entry = {
                "scope_id": c["scope_id"],
                "ad_variant_id": c["ad_variant_id"],
                "funded": c["allocated_usd"] > 0,
                "numerator": num,
                "denominator": den,
                "current_rate_pct": out_01_format_number(rate_frac),
                "operator": op,
                "limit_pct": out_01_format_number(limit_pct),
                "max_tolerable_failures": max_tol,
                "additional_tolerable_failures": add_tol,
                "stress_test_plus_1_pct": out_01_format_number(plus_1_frac),
                "stress_test_plus_1_passes": plus_1_ok,
                "margin_cushion_pp": out_01_format_number(cushion),
            }
        else:
            q = (limit_pct * Fraction(den)) / Fraction(100)
            min_req = q.numerator // q.denominator + (1 if q.numerator % q.denominator else 0)
            surplus = num - min_req
            cushion = rate_frac - limit_pct
            entry = {
                "scope_id": c["scope_id"],
                "ad_variant_id": c["ad_variant_id"],
                "funded": c["allocated_usd"] > 0,
                "numerator": num,
                "denominator": den,
                "current_rate_pct": out_01_format_number(rate_frac),
                "operator": op,
                "limit_pct": out_01_format_number(limit_pct),
                "min_required_successes": min_req,
                "surplus_above_floor": surplus,
                "margin_cushion_pp": out_01_format_number(cushion),
            }
        items.append(entry)

    funded_items = [x for x in items if x["funded"]]
    focus = funded_items[0] if funded_items else (items[0] if items else None)
    if focus and op == "<=":
        fallback = (
            f"Tolerance ({focus['ad_variant_id']}@{focus['scope_id']}): {focus['numerator']}/{focus['denominator']} "
            f"({focus['current_rate_pct']}% vs {focus['limit_pct']}%): max tolerable={focus['max_tolerable_failures']}, "
            f"additional={focus['additional_tolerable_failures']}, +1 stress={focus['stress_test_plus_1_pct']}% "
            f"(passes={focus['stress_test_plus_1_passes']}), cushion={focus['margin_cushion_pp']} pp."
        )
    elif focus:
        fallback = (
            f"Tolerance ({focus['ad_variant_id']}@{focus['scope_id']}): {focus['numerator']}/{focus['denominator']} "
            f"({focus['current_rate_pct']}% vs {op} {focus['limit_pct']}%): cushion={focus['margin_cushion_pp']} pp."
        )
    else:
        fallback = "Tolerance analysis: no confirmed secondary cohort available at as_of."

    return {
        "candidates": items,
        "evidence_ids_used": evidence_ids,
        "fallback_sentence": fallback,
    }


def ext_02_analyze_pending_counterfactual(
    annotated_candidates: list[dict[str, Any]],
    request_ctx: dict[str, Any],
    switch_bundle: dict[str, Any],
) -> Optional[dict[str, Any]]:
    """EXT-02: Compare pending variants against the best funded placement using exact math."""
    pending_cands = [
        c for c in annotated_candidates
        if c["primary"]["status"] == "pending" or c["secondary"]["status"] == "pending"
    ]
    if "EXT-02" not in switch_bundle.get("rules_triggered", []) and not pending_cands:
        return None

    objective = request_ctx["objective"]
    funded = [c for c in annotated_candidates if c["allocated_usd"] > 0]
    best_funded = funded[0] if funded else None
    evidence_ids: list[str] = []

    if best_funded:
        for o in best_funded.get("outcome_reports", []):
            if o["report_id"] not in evidence_ids:
                evidence_ids.append(o["report_id"])
        for s in best_funded.get("secondary_reports", []):
            if s["report_id"] not in evidence_ids:
                evidence_ids.append(s["report_id"])

    comparisons: list[dict[str, Any]] = []
    for pc in pending_cands:
        for o in pc.get("outcome_reports", []):
            if o["report_id"] not in evidence_ids:
                evidence_ids.append(o["report_id"])
        for s in pc.get("secondary_reports", []):
            if s["report_id"] not in evidence_ids:
                evidence_ids.append(s["report_id"])

        p_st = pc["primary"]["status"]
        s_st = pc["secondary"]["status"]
        p_val = pc["primary"]["raw_value"]
        can_beat: Optional[bool] = None
        note = ""

        if best_funded is None:
            can_beat = True if p_st == "confirmed" else None
            note = "No placement currently funded; settling within secondary limit would make candidate eligible."
        elif p_st == "confirmed" and p_val is not None and pc["spend_usd"] > 0:
            w_val = best_funded["primary"]["raw_value"]
            if objective == "cost_per_outcome":
                can_beat = p_val < w_val
            elif objective in ("max_confirmed_outcomes", "net_value"):
                p_score = p_val / pc["spend_usd"]
                w_score = w_val / best_funded["spend_usd"]
                can_beat = p_score > w_score
            note = (
                f"Confirmed primary={out_01_format_number(p_val)} {pc['primary']['unit']} vs "
                f"winner {best_funded['ad_variant_id']}@{best_funded['scope_id']}="
                f"{out_01_format_number(w_val)} {best_funded['primary']['unit']}."
            )
        else:
            note = f"Primary status is {p_st}; cannot verify counterfactual ranking before primary settles."

        comparisons.append(
            {
                "scope_id": pc["scope_id"],
                "ad_variant_id": pc["ad_variant_id"],
                "primary_status": p_st,
                "secondary_status": s_st,
                "primary_value": out_01_format_number(p_val),
                "primary_unit": pc["primary"]["unit"],
                "winner_ad_variant_id": best_funded["ad_variant_id"] if best_funded else None,
                "winner_scope_id": best_funded["scope_id"] if best_funded else None,
                "winner_primary_value": out_01_format_number(best_funded["primary"]["raw_value"]) if best_funded else None,
                "can_beat_winner": can_beat,
                "note": note,
            }
        )

    if comparisons:
        c0 = comparisons[0]
        fallback = (
            f"Pending counterfactual ({c0['ad_variant_id']}@{c0['scope_id']}): "
            f"can_beat_winner={c0['can_beat_winner']} ({c0['note']})"
        )
    else:
        fallback = "Pending counterfactual: no pending placements found at as_of."

    return {
        "pending_candidates": comparisons,
        "evidence_ids_used": evidence_ids,
        "fallback_sentence": fallback,
    }


def ext_04_analyze_per_100(
    annotated_candidates: list[dict[str, Any]],
    ext_11_res: Optional[dict[str, Any]],
    switch_bundle: dict[str, Any],
) -> Optional[dict[str, Any]]:
    """EXT-04: Compute exact outcomes per $100 spend and CTA clicks per 100 video starts."""
    if "EXT-04" not in switch_bundle.get("rules_triggered", []):
        return None

    spend_metrics: list[dict[str, Any]] = []
    evidence_ids: list[str] = []
    for c in annotated_candidates:
        if c["primary"]["status"] == "confirmed" and c["qualifying_outcomes"] is not None and c["spend_usd"] > 0:
            per_100 = Fraction(c["qualifying_outcomes"] * 100) / c["spend_usd"]
            for d in c.get("deliveries", []):
                if d["delivery_id"] not in evidence_ids:
                    evidence_ids.append(d["delivery_id"])
            for o in c.get("outcome_reports", []):
                if o["report_id"] not in evidence_ids:
                    evidence_ids.append(o["report_id"])
            spend_metrics.append(
                {
                    "scope_id": c["scope_id"],
                    "ad_variant_id": c["ad_variant_id"],
                    "outcomes": c["qualifying_outcomes"],
                    "spend_usd": out_01_format_number(c["spend_usd"]),
                    "outcomes_per_100_usd": out_01_format_number(per_100),
                }
            )

    video_metrics: list[dict[str, Any]] = []
    if ext_11_res:
        for seg in ext_11_res.get("segments", []):
            if seg["segment_report_id"] not in evidence_ids:
                evidence_ids.append(seg["segment_report_id"])
            video_metrics.append(
                {
                    "segment_report_id": seg["segment_report_id"],
                    "delivery_id": seg["delivery_id"],
                    "timestamp_range": seg["timestamp_range"],
                    "cta_clicks": seg["cta_clicks"],
                    "playbacks_at_start": seg["playbacks_at_start"],
                    "cta_clicks_per_100_playbacks": seg["cta_clicks_per_100_playbacks"],
                }
            )

    parts: list[str] = []
    for sm in spend_metrics:
        parts.append(f"{sm['ad_variant_id']}@{sm['scope_id']}={sm['outcomes_per_100_usd']}/$100")
    for vm in video_metrics[:2]:
        parts.append(f"{vm['segment_report_id']}({vm['timestamp_range']})={vm['cta_clicks_per_100_playbacks']}/100 starts")
    fallback = "Per-100 normalized metrics: " + (", ".join(parts) if parts else "none confirmed") + "."

    return {
        "outcomes_per_100_usd": spend_metrics,
        "video_cta_per_100_playbacks": video_metrics,
        "evidence_ids_used": evidence_ids,
        "fallback_sentence": fallback,
    }


def ext_14_analyze_uncertainty_bounds(
    annotated_candidates: list[dict[str, Any]],
    request_ctx: dict[str, Any],
    switch_bundle: dict[str, Any],
) -> Optional[dict[str, Any]]:
    """EXT-14: Compute exact best-case and worst-case uncertainty bounds from audit counts."""
    if "EXT-14" not in switch_bundle.get("rules_triggered", []):
        return None

    question = request_ctx.get("question") or ""
    op = request_ctx["secondary_operator"]
    limit_pct: Fraction = request_ctx["secondary_limit_pct"]

    m_tot = re.search(r"fixed\s+(\d+)[-\w]*\s+cohort:\s*(\d+)\s+have been adjudicated\s+and\s+([a-z0-9]+)\s+are unresolved", question, re.I)
    m_rec = re.search(r"audit handoff records\s+(\d+)\s+misroutes?\s+among the\s+(\d+)\s+adjudicated", question, re.I)
    if not (m_tot and m_rec):
        return None

    total_cohort = int(m_tot.group(1))
    adjudicated_count = int(m_tot.group(2))
    unresolved_count = _parse_int_or_word(m_tot.group(3)) or 0
    adjudicated_failures = int(m_rec.group(1))

    best_frac = Fraction(adjudicated_failures * 100, total_cohort)
    worst_num = adjudicated_failures + unresolved_count
    worst_frac = Fraction(worst_num * 100, total_cohort)
    if op == "<=":
        worst_passes = Fraction(worst_num * 100) <= limit_pct * Fraction(total_cohort)
        max_tol = int((limit_pct * Fraction(total_cohort)) // Fraction(100))
        add_tol = max_tol - adjudicated_failures
    else:
        worst_passes = Fraction(worst_num * 100) >= limit_pct * Fraction(total_cohort)
        max_tol = 0
        add_tol = 0

    evidence_ids: list[str] = [request_ctx["case_id"]]
    matched_sec_ids: list[str] = []
    for c in annotated_candidates:
        for sr in c.get("secondary_reports", []):
            if sr.get("denominator") == total_cohort and sr.get("numerator") is None:
                matched_sec_ids.append(sr["report_id"])
                if sr["report_id"] not in evidence_ids:
                    evidence_ids.append(sr["report_id"])

    best_num_fmt = out_01_format_number(best_frac)
    worst_num_fmt = out_01_format_number(worst_frac)
    fallback = (
        f"Uncertainty bounds ({adjudicated_count}/{total_cohort} adjudicated, {adjudicated_failures} failures, "
        f"{unresolved_count} unresolved): best_case={best_num_fmt}%, worst_case={worst_num_fmt}% "
        f"(passes {op} {out_01_format_number(limit_pct)}%: {worst_passes}); "
        f"additional tolerable failures={add_tol}."
    )
    return {
        "total_cohort": total_cohort,
        "adjudicated_count": adjudicated_count,
        "adjudicated_failures": adjudicated_failures,
        "unresolved_count": unresolved_count,
        "best_case_pct": best_num_fmt,
        "worst_case_pct": worst_num_fmt,
        "operator": op,
        "limit_pct": out_01_format_number(limit_pct),
        "worst_case_passes": worst_passes,
        "max_tolerable_failures": max_tol,
        "additional_tolerable_failures": add_tol,
        "matched_secondary_report_ids": matched_sec_ids,
        "evidence_ids_used": evidence_ids,
        "fallback_sentence": fallback,
    }
