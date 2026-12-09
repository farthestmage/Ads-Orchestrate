"""Stage 4: Primary & secondary metrics and statuses with exact Fraction math (MET-01..03)."""

from __future__ import annotations

from fractions import Fraction
from typing import Any, Optional

from .templates import classify_measurement_definition
from .visibility import vis_04_is_unsettled


def alloc_07_resolve_block_price(
    candidate: dict[str, Any],
    request_ctx: dict[str, Any],
    switch_bundle: Optional[dict[str, Any]],
    ambiguities: list[str],
) -> tuple[Fraction, Optional[str]]:
    """ALLOC-07: Resolve block price with explicit precedence:
    1) signed block amount in active ad_limits.reason
    2) active ad_limits.max_spend_usd
    3) request.budget_usd fallback
    Logs any disagreement between (1) and (2).
    """
    sid = candidate["scope_id"]
    aid = candidate["ad_variant_id"]
    block_cfg = (switch_bundle or {}).get("block_mode", {})
    info = block_cfg.get("block_prices_by_sa", {}).get((sid, aid))
    ad_cap = candidate.get("ad_cap_usd")
    if info and info.get("reason_price") is not None:
        r_price: Fraction = info["reason_price"]
        if ad_cap is not None and r_price != ad_cap:
            msg = (
                f"ALLOC-07 ({sid}, {aid}): signed block price ${r_price} in {info['limit_id']} "
                f"disagrees with ad_limits.max_spend_usd ${ad_cap}; using signed reason price."
            )
            ambiguities.append(msg)
            return r_price, msg
        return r_price, None
    if ad_cap is not None:
        return ad_cap, None
    return request_ctx["budget_usd"], None


def ext_03_project_outcomes(block_price: Fraction, hist_outcomes: int, hist_spend: Fraction) -> int:
    """EXT-03: Exact floor projection floor(B * O / S)."""
    return int((block_price * Fraction(hist_outcomes)) // hist_spend)


def met_07_resolve_outcome_value(
    candidate: dict[str, Any],
    request_ctx: dict[str, Any],
    switch_bundle: Optional[dict[str, Any]],
    ambiguities: list[str],
) -> tuple[Optional[Fraction], Fraction]:
    """MET-07: Resolve per-outcome value V_a and effective incentive I."""
    base_inc: Fraction = request_ctx["incentive_cost_usd"]
    if request_ctx["objective"] != "net_value":
        return request_ctx["outcome_value_usd"], base_inc
    if request_ctx["outcome_value_usd"] is not None:
        return request_ctx["outcome_value_usd"], base_inc

    ad_id = candidate["ad_variant_id"]
    as_of = request_ctx["as_of"]
    hidden_cfg = (switch_bundle or {}).get("hidden_per_ad_values", {})
    per_ad = hidden_cfg.get("per_ad_contributions", {})
    entry = per_ad.get(ad_id)
    if entry is None:
        return None, base_inc
    eff_on = entry.get("effective_on")
    if eff_on is not None and eff_on > as_of:
        ambiguities.append(f"MET-07 ({ad_id}): contribution terms effective_on={eff_on} > as_of={as_of}.")
        return None, base_inc
    eff_inc = Fraction(0) if entry.get("already_net_of_incentive") else base_inc
    return entry["contribution_usd"], eff_inc


def met_03_primary_status(
    candidate: dict[str, Any],
    request_ctx: dict[str, Any],
    ambiguities: list[str],
    resolved_outcome_val: Optional[Fraction] = None,
) -> tuple[str, Optional[int], Fraction]:
    """MET-03: Determine primary status, qualifying outcome count, and total spend_usd."""
    as_of = request_ctx["as_of"]
    objective = request_ctx["objective"]
    deliveries = candidate["deliveries"]
    outcome_rows = candidate["outcome_reports"]

    total_spend = sum((Fraction(str(d["spend_usd"])) for d in deliveries), Fraction(0))

    if not candidate["pool_safe"]:
        if candidate["pool_note"] == "all_batches_pending_review":
            return "pending", None, total_spend
        return "unavailable", None, total_spend

    if len(outcome_rows) != len(deliveries) or not outcome_rows:
        return "unavailable", None, total_spend

    for row in outcome_rows:
        cat, norm = classify_measurement_definition(row.get("measurement_definition"))
        if cat == "unknown":
            ambiguities.append(
                f"Unrecognized measurement_definition on {row['report_id']}: {norm}"
            )
            return "unavailable", None, total_spend
        if cat == "pending_review":
            return "pending", None, total_spend
        if cat == "partial_window":
            return "partial_window", None, total_spend
        if cat == "non_qualifying_or_funnel" or row.get("stage") != "outcome":
            ambiguities.append(
                f"Non-qualifying/funnel measurement_definition on outcome {row['report_id']}: {norm}"
            )
            return "unavailable", None, total_spend
        if vis_04_is_unsettled(row, "count", as_of):
            return "pending", None, total_spend

    total_outcomes = sum(int(row["count"]) for row in outcome_rows)

    if objective == "cost_per_outcome" and total_outcomes == 0:
        return "unavailable", 0, total_spend

    eff_oval = resolved_outcome_val if resolved_outcome_val is not None else request_ctx["outcome_value_usd"]
    if objective == "net_value" and eff_oval is None:
        return "unavailable", total_outcomes, total_spend

    return "confirmed", total_outcomes, total_spend


def met_03_secondary_status_for_rows(
    sec_rows: list[dict[str, Any]],
    deliveries: list[dict[str, Any]],
    pool_safe: bool,
    pool_note: Optional[str],
    as_of: str,
) -> tuple[str, Optional[int], Optional[int]]:
    """MET-03 / MET-04: Determine secondary status, numerator, and denominator for a metric's rows.

    Zero denominator (denominator == 0) is always 'unavailable', never a pass.
    """
    if not pool_safe and pool_note != "all_batches_pending_review":
        return "unavailable", None, None

    if len(sec_rows) != len(deliveries) or not sec_rows:
        return "unavailable", None, None

    for row in sec_rows:
        if vis_04_is_unsettled(row, "numerator", as_of):
            return "pending", None, None

    total_num = sum(int(row["numerator"]) for row in sec_rows)
    total_den = sum(int(row["denominator"]) for row in sec_rows)

    if total_den == 0:
        return "unavailable", total_num, 0

    return "confirmed", total_num, total_den


def met_03_secondary_status(
    candidate: dict[str, Any],
    request_ctx: dict[str, Any],
) -> tuple[str, Optional[int], Optional[int]]:
    """MET-03: Determine secondary status, numerator, and denominator for request.secondary_metric."""
    return met_03_secondary_status_for_rows(
        candidate["secondary_reports"],
        candidate["deliveries"],
        candidate["pool_safe"],
        candidate["pool_note"],
        request_ctx["as_of"],
    )


def met_01_compute_primary(
    objective: str,
    status: str,
    spend_usd: Fraction,
    outcomes: Optional[int],
    outcome_value_usd: Optional[Fraction],
    incentive_cost_usd: Fraction,
) -> tuple[Optional[Fraction], str]:
    """MET-01: Compute exact primary metric Fraction and unit."""
    unit = "count" if objective == "max_confirmed_outcomes" else "USD"
    if status != "confirmed" or outcomes is None:
        return None, unit

    if objective == "cost_per_outcome":
        if outcomes <= 0:
            return None, unit
        return spend_usd / Fraction(outcomes), unit

    if objective == "max_confirmed_outcomes":
        return Fraction(outcomes), unit

    if objective == "net_value":
        if outcome_value_usd is None:
            return None, unit
        net_val = Fraction(outcomes) * (outcome_value_usd - incentive_cost_usd) - spend_usd
        return net_val, unit

    raise ValueError(f"Unsupported objective: {objective}")


def met_02_compute_secondary(
    status: str,
    numerator: Optional[int],
    denominator: Optional[int],
    operator: str,
    limit_pct: Fraction,
) -> tuple[Optional[Fraction], Optional[bool]]:
    """MET-02: Compute exact secondary percentage Fraction and exact limit check."""
    if status != "confirmed" or numerator is None or denominator is None or denominator <= 0:
        return None, None

    raw_pct = Fraction(numerator * 100, denominator)
    if operator == "<=":
        meets = (Fraction(numerator * 100) <= limit_pct * Fraction(denominator))
    elif operator == ">=":
        meets = (Fraction(numerator * 100) >= limit_pct * Fraction(denominator))
    elif operator == "==":
        meets = (Fraction(numerator * 100) == limit_pct * Fraction(denominator))
    else:
        raise ValueError(f"Unsupported secondary_operator: {operator}")

    return raw_pct, meets


def met_04_evaluate_extra_secondaries(
    candidate: dict[str, Any],
    request_ctx: dict[str, Any],
    switch_bundle: Optional[dict[str, Any]],
) -> list[dict[str, Any]]:
    """MET-04 / ELIG-10: Evaluate all additional secondary limits from question switches."""
    if not switch_bundle:
        return []
    extra_cfg = switch_bundle.get("extra_secondary_cap", {})
    if not extra_cfg.get("enabled"):
        return []

    by_metric = candidate.get("secondary_reports_by_metric", {})
    results: list[dict[str, Any]] = []
    for lim in extra_cfg.get("limits", []):
        m_name = lim.get("metric") or request_ctx["secondary_metric"]
        rows = by_metric.get(m_name)
        if rows is None and m_name == request_ctx["secondary_metric"]:
            rows = candidate.get("secondary_reports", [])
        rows = rows or []
        st, num, den = met_03_secondary_status_for_rows(
            rows,
            candidate["deliveries"],
            candidate["pool_safe"],
            candidate["pool_note"],
            request_ctx["as_of"],
        )
        raw_val, meets = met_02_compute_secondary(
            st, num, den, lim["operator"], lim["limit_pct"]
        )
        results.append(
            {
                "name": m_name,
                "raw_value": raw_val,
                "unit": "percent",
                "status": st,
                "operator": lim["operator"],
                "limit": lim["limit_pct"],
                "meets_limit": meets,
                "numerator": num,
                "denominator": den,
                "scope_level": lim.get("scope_level", "placement"),
            }
        )
    return results


def evaluate_candidate_metrics(
    candidate: dict[str, Any],
    request_ctx: dict[str, Any],
    ambiguities: list[str],
    switch_bundle: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Compute full primary and secondary metric evaluations on a candidate dict."""
    resolved_oval, resolved_inc = met_07_resolve_outcome_value(
        candidate, request_ctx, switch_bundle, ambiguities
    )
    p_status, outcomes, spend_usd = met_03_primary_status(
        candidate, request_ctx, ambiguities, resolved_outcome_val=resolved_oval
    )

    hist_spend = spend_usd
    hist_outcomes = outcomes
    block_price_usd: Optional[Fraction] = None
    block_price_disagreement: Optional[str] = None

    block_on = bool((switch_bundle or {}).get("block_mode", {}).get("enabled"))
    bundle_on = bool((switch_bundle or {}).get("bundle_mode", {}).get("enabled"))
    proj_on = bool((switch_bundle or {}).get("projection_needed", {}).get("enabled"))

    if block_on:
        block_price_usd, block_price_disagreement = alloc_07_resolve_block_price(
            candidate, request_ctx, switch_bundle, ambiguities
        )

    if proj_on and not bundle_on and p_status == "confirmed" and outcomes is not None and spend_usd > 0:
        b_price = block_price_usd if block_price_usd is not None else request_ctx["budget_usd"]
        proj_o = ext_03_project_outcomes(b_price, outcomes, spend_usd)
        p_status = "projected"
        spend_usd = b_price
        outcomes = proj_o
        unit = "count" if request_ctx["objective"] == "max_confirmed_outcomes" else "USD"
        if request_ctx["objective"] == "max_confirmed_outcomes":
            p_raw, p_unit = Fraction(proj_o), unit
        elif request_ctx["objective"] == "net_value":
            if resolved_oval is None:
                p_raw, p_unit = None, unit
                p_status = "unavailable"
            else:
                p_raw = Fraction(proj_o) * (resolved_oval - resolved_inc) - b_price
                p_unit = unit
        elif request_ctx["objective"] == "cost_per_outcome":
            p_raw = (b_price / Fraction(proj_o)) if proj_o > 0 else None
            p_unit = unit
        else:
            raise ValueError(f"Unsupported objective: {request_ctx['objective']}")
    else:
        p_raw, p_unit = met_01_compute_primary(
            request_ctx["objective"],
            p_status,
            spend_usd,
            outcomes,
            resolved_oval,
            resolved_inc,
        )

    s_status, sec_num, sec_den = met_03_secondary_status(candidate, request_ctx)
    s_raw, meets_limit = met_02_compute_secondary(
        s_status,
        sec_num,
        sec_den,
        request_ctx["secondary_operator"],
        request_ctx["secondary_limit_pct"],
    )

    extra_secondaries = met_04_evaluate_extra_secondaries(candidate, request_ctx, switch_bundle)
    all_secondaries_pass = (
        s_status == "confirmed"
        and meets_limit is True
        and all(ex["status"] == "confirmed" and ex["meets_limit"] is True for ex in extra_secondaries)
    )

    return {
        **candidate,
        "spend_usd": spend_usd,
        "qualifying_outcomes": outcomes,
        "historical_spend_usd": hist_spend,
        "historical_outcomes": hist_outcomes,
        "block_price_usd": block_price_usd,
        "block_price_disagreement": block_price_disagreement,
        "primary": {
            "name": request_ctx["objective"],
            "raw_value": p_raw,
            "unit": p_unit,
            "status": p_status,
        },
        "secondary": {
            "name": request_ctx["secondary_metric"],
            "raw_value": s_raw,
            "unit": "percent",
            "status": s_status,
            "operator": request_ctx["secondary_operator"],
            "limit": request_ctx["secondary_limit_pct"],
            "meets_limit": meets_limit,
            "numerator": sec_num,
            "denominator": sec_den,
        },
        "extra_secondaries": extra_secondaries,
        "all_secondaries_pass": all_secondaries_pass,
    }
