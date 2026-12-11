"""Independent visibility gates (VIS-01..05), pooling (POOL-01), and metric recomputation."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any

from .loader import DatasetBundle

PROHIBITED_POOL_RE = re.compile(
    r"(automatic audience expansion|replenished|contains repeat(?:ed)?|unlinked roster|"
    r"already exposed|overlapping|overlap|contaminat|duplicate subjects|"
    r"legacy crm household mapping|cannot be joined|cannot clear household overlap|"
    r"\b(?:publisher check|deduplication|reconciliation)\b[^.]{0,110}\b(?:open|pending|incomplete)\b|"
    r"\b(?:open|pending|incomplete)\s+(?:publisher check|deduplication|reconciliation)\b)",
    re.IGNORECASE,
)
POOL_DEFINITION_FLAG = "Compatible measurement_definition wording differs"
DISJOINT_POOL_RE = re.compile(
    r"(disjoint|mutually exclusive|one eligible assignment per subject|"
    r"reconciliation found one|passed deduplication and no replacements)",
    re.IGNORECASE,
)
RANDOMIZED_ARM_RE = re.compile(r"\brandom(?:ized|ly)?\b", re.IGNORECASE)
NON_QUALIFYING_DEF_RE = re.compile(
    r"(operational\s+dashboard\s+export|dashboard\s+placeholder|"
    r"provisional\b.*\b(?:completions|export|snapshot)|non[- ]qualifying)",
    re.IGNORECASE,
)
PARTIAL_WINDOW_RE = re.compile(
    r"(partial export|is incomplete|only the first)",
    re.IGNORECASE,
)
PENDING_DEF_RE = re.compile(
    r"(reconciliation.*(open|pending)|review.*(open|pending)|still open|awaiting settlement)",
    re.IGNORECASE,
)
_BLOCK_REASON_PRICE_RE = re.compile(
    r"(?:signed\s+indivisible\s+booking[^$]*\$(\d+(?:\.\d+)?)\s+total|"
    r"this\s+full\s+\$(\d+(?:\.\d+)?)\s+booking)",
    re.IGNORECASE,
)


@dataclass
class RecomputedCandidate:
    """Independently recomputed metrics and governing record IDs for one (scope_id, ad_id)."""

    scope_id: str
    ad_id: str
    visible_delivery_ids: list[str]
    pooling_allowed: bool
    pooling_reason: str | None
    spend_usd: float
    qualifying_outcomes: int | None
    outcome_report_ids: list[str]
    secondary_report_ids: list[str]
    governing_limit_id: str | None
    governing_limit_usd: float | None
    remaining_capacity: int | None
    primary_name: str
    primary_value: float | None
    primary_status: str
    secondary_name: str
    secondary_value: float | None
    secondary_numerator: int | None
    secondary_denominator: int | None
    secondary_raw_pct: float | None
    secondary_status: str
    secondary_operator: str
    secondary_limit_pct: float
    meets_limit: bool | None
    per_dollar_score: float | None
    secondary_fraction: Fraction | None = None
    extra_secondary_results: list[dict[str, Any]] = field(default_factory=list)
    block_price_usd: float | None = None
    block_price_disagreement: str | None = None
    projected_outcomes: int | None = None
    projected_primary_value: float | None = None
    notes: list[str] = field(default_factory=list)


def get_visible_deliveries(
    bundle: DatasetBundle, scope_id: str, ad_id: str, as_of: str
) -> list[dict[str, Any]]:
    """Return deliveries for (scope_id, ad_id) dated on or before as_of (VIS-02)."""
    rows = bundle.deliveries_by_scope_ad.get((scope_id, ad_id), [])
    return sorted(
        [r for r in rows if r["delivery_date"] <= as_of],
        key=lambda r: (r["delivery_date"], r["delivery_id"]),
    )


def get_governing_ad_limit(
    bundle: DatasetBundle, scope_id: str, ad_id: str, as_of: str
) -> dict[str, Any] | None:
    """Select the governing ad_limits row under VIS-02 and VIS-05."""
    rows = [
        r
        for r in bundle.ad_limits_by_scope_ad.get((scope_id, ad_id), [])
        if r["effective_on"] <= as_of and r["reported_on"] <= as_of
    ]
    if not rows:
        return None
    rows.sort(
        key=lambda r: (r["effective_on"], r["reported_on"], r["limit_id"]),
        reverse=True,
    )
    return rows[0]


def is_non_qualifying_outcome_row(row: dict[str, Any]) -> bool:
    """Return True when an outcome_reports row is non-outcome stage or operational/provisional export (VIS-03)."""
    if row.get("stage") != "outcome":
        return True
    mdef = row.get("measurement_definition") or ""
    return bool(NON_QUALIFYING_DEF_RE.search(mdef))


def get_latest_outcome_report(
    bundle: DatasetBundle,
    delivery_id: str,
    event: str,
    as_of: str,
    stage: str = "outcome",
    exclude_non_qualifying: bool = True,
) -> dict[str, Any] | None:
    """Select the single latest visible outcome report under VIS-02 and VIS-03."""
    rows = []
    for r in bundle.outcome_reports_by_delivery.get(delivery_id, []):
        if r["reported_on"] > as_of or r["event"] != event or r["stage"] != stage:
            continue
        if exclude_non_qualifying and stage == "outcome" and is_non_qualifying_outcome_row(r):
            continue
        rows.append(r)
    if not rows:
        return None
    rows.sort(key=lambda r: (r["reported_on"], r["report_id"]), reverse=True)
    return rows[0]


def has_all_outcome_rows_excluded(
    bundle: DatasetBundle,
    delivery_id: str,
    event: str,
    as_of: str,
) -> bool:
    """Return True if visible stage=='outcome' rows exist for (delivery_id, event) but all are excluded by VIS-03."""
    vis_outcome = [
        r
        for r in bundle.outcome_reports_by_delivery.get(delivery_id, [])
        if r["reported_on"] <= as_of and r["event"] == event and r["stage"] == "outcome"
    ]
    return bool(vis_outcome) and all(is_non_qualifying_outcome_row(r) for r in vis_outcome)


def get_latest_secondary_report(
    bundle: DatasetBundle,
    delivery_id: str,
    metric: str,
    as_of: str,
) -> dict[str, Any] | None:
    """Select the single latest visible secondary report under VIS-02 and VIS-03."""
    rows = [
        r
        for r in bundle.secondary_reports_by_delivery.get(delivery_id, [])
        if r["reported_on"] <= as_of and r["metric"] == metric
    ]
    if not rows:
        return None
    rows.sort(key=lambda r: (r["reported_on"], r["report_id"]), reverse=True)
    return rows[0]


def check_delivery_pooling(
    bundle: DatasetBundle,
    delivery_ids: list[str],
    outcome_reports: list[dict[str, Any] | None],
    as_of: str,
) -> tuple[bool, str | None]:
    """Evaluate POOL-01 pooling safety (clauses a and b) across multiple deliveries."""
    if len(delivery_ids) <= 1:
        return True, None

    events = {rep.get("event") for rep in outcome_reports if rep is not None}
    if len(events) > 1:
        return False, f"Incompatible events across deliveries: {sorted(events)}"

    defs = {
        (rep.get("measurement_definition") or "").strip()
        for rep in outcome_reports
        if rep is not None
    }
    for definition in sorted(defs):
        if PROHIBITED_POOL_RE.search(definition):
            return False, f"Prohibited pooling in measurement_definition: {definition}"
    if len(defs) > 1 and any(
        NON_QUALIFYING_DEF_RE.search(definition) or PARTIAL_WINDOW_RE.search(definition)
        or PENDING_DEF_RE.search(definition) for definition in defs
    ):
        return False, f"Incompatible measurement definitions: {sorted(defs)}"
    wording_note = f". {POOL_DEFINITION_FLAG}: {sorted(defs)}" if len(defs) > 1 else ""

    visible_ab_rows: list[dict[str, Any]] = []
    ab_rows_by_delivery: dict[str, list[dict[str, Any]]] = {}
    for did in delivery_ids:
        delivery = bundle.deliveries_by_id.get(did)
        if delivery is None or delivery["delivery_date"] > as_of:
            return False, f"Delivery {did} is outside the cutoff"
        rows = [ab for ab in bundle.ab_tests_by_delivery.get(did, []) if ab["reported_on"] <= as_of]
        ab_rows_by_delivery[did] = rows
        visible_ab_rows.extend(rows)

    for ab in visible_ab_rows:
        m = ab["assignment_method"]
        if PROHIBITED_POOL_RE.search(m):
            return False, f"Prohibited pooling in ab_tests.assignment_method: {m}"

    if not all(ab_rows_by_delivery.values()):
        return False, "Multi-delivery pair has no visible ab_tests confirmation"

    # Clause (a): explicit disjoint/deduplicated roster confirmation
    same_arm = set.intersection(*[
        {(ab["comparison_id"], ab["arm_id"]) for ab in rows}
        for rows in ab_rows_by_delivery.values()
    ])
    if any(
        (ab["comparison_id"], ab["arm_id"]) in same_arm
        and DISJOINT_POOL_RE.search(ab["assignment_method"] or "")
        for ab in visible_ab_rows
    ):
        return True, "Deliveries confirmed disjoint/deduplicated (POOL-01a)" + wording_note

    # Clause (b): same-scope deliveries belonging to the same randomized ab_tests arm without contamination
    scope_ids = {
        bundle.deliveries_by_id[did]["scope_id"]
        for did in delivery_ids
        if did in bundle.deliveries_by_id
    }
    if len(scope_ids) == 1 and all(ab_rows_by_delivery.get(did) for did in delivery_ids):
        arm_sets = [
            {
                (ab["comparison_id"], ab["arm_id"])
                for ab in ab_rows_by_delivery[did]
                if RANDOMIZED_ARM_RE.search(ab["assignment_method"])
            }
            for did in delivery_ids
        ]
        shared_randomized_arms = set.intersection(*arm_sets) if arm_sets else set()
        if shared_randomized_arms:
            return True, "Same-scope deliveries of same randomized arm (POOL-01b)" + wording_note

    return False, "Multi-delivery ab_tests assignment_method lacks disjoint or same-scope randomized arm confirmation"


def _extract_reason_contribution(reason: str) -> tuple[float | None, bool]:
    m = re.search(
        r"contribution\s+(?:is\s+)?\$\s*(\d+(?:\.\d+)?)\s*(?:per\s+(?:qualifying\s+)?(?:order|unit|outcome))?"
        r"|\$\s*(\d+(?:\.\d+)?)\s+per\s+(?:qualifying\s+)?(?:order|unit|outcome)",
        reason,
        re.I,
    )
    if m and "contribution" in reason.lower():
        already_net = bool(
            re.search(r"already\s+reflect\s+returns\s+and\s+offer\s+credits", reason, re.I)
        )
        return float(m.group(1) or m.group(2)), already_net
    return None, False


def resolve_block_price(
    gov_limit: dict[str, Any] | None,
    budget_usd: float,
) -> tuple[float | None, str | None]:
    """Resolve ALLOC-07 block price: (1) ad_limits.reason -> (2) ad_limits.max_spend_usd -> (3) budget_usd."""
    reason_price: float | None = None
    limit_price: float | None = None
    if gov_limit is not None:
        reason = gov_limit.get("reason") or ""
        m = _BLOCK_REASON_PRICE_RE.search(reason)
        if m:
            reason_price = float(m.group(1) or m.group(2))
        if gov_limit.get("max_spend_usd") is not None:
            limit_price = float(gov_limit["max_spend_usd"])

    disagreement: str | None = None
    if reason_price is not None:
        if limit_price is not None and abs(reason_price - limit_price) > 0.01:
            disagreement = f"Block price reason ${reason_price:.2f} != ad_limit ${limit_price:.2f}"
        return reason_price, disagreement
    if limit_price is not None:
        return limit_price, None
    return budget_usd, None


def compute_floor_projection(
    block_price: float,
    spend_usd: float,
    outcomes: int,
    objective: str,
    val_per_outcome: float | None,
    incentive: float,
) -> tuple[int | None, float | None]:
    """Compute EXT-03 floor projection: floor(B * O / S) and projected primary value."""
    if spend_usd <= 0:
        return None, None
    proj_o = math.floor(Fraction(str(block_price)) * outcomes / Fraction(str(spend_usd)))
    if objective == "max_confirmed_outcomes":
        return proj_o, float(proj_o)
    if objective == "net_value":
        if val_per_outcome is None:
            return proj_o, None
        proj_nv = round(proj_o * (val_per_outcome - incentive) - block_price, 2)
        return proj_o, proj_nv
    return proj_o, None


def _is_row_pending(row: dict[str, Any], value_key: str, as_of: str) -> bool:
    if row[value_key] is None:
        return True
    if row.get("settles_on") is not None and row["settles_on"] > as_of:
        return True
    mdef = row.get("measurement_definition") or ""
    if PENDING_DEF_RE.search(mdef):
        return True
    return False


def eval_fraction_operator(pct_frac: Fraction, operator: str, limit_pct: float) -> bool:
    """Compare exact rational percentage against limit_pct without float rounding (MET-02 / MET-04)."""
    lim_frac = Fraction(str(limit_pct))
    if operator == "<=":
        return pct_frac <= lim_frac
    if operator == ">=":
        return pct_frac >= lim_frac
    if operator == "==":
        return pct_frac == lim_frac
    raise ValueError(f"Unsupported secondary_operator: {operator!r}")


def _eval_secondary_metric_rows(
    sec_reps: list[dict[str, Any] | None],
    sec_op: str,
    sec_limit: float,
    as_of: str,
    pooling_allowed: bool = True,
) -> dict[str, Any]:
    """Evaluate a secondary metric across delivery rows using exact Fractions and MET-03/04."""
    sec_ids = [r["report_id"] for r in sec_reps if r is not None]
    if not pooling_allowed or any(r is None for r in sec_reps):
        return {
            "report_ids": sec_ids,
            "status": "unavailable",
            "numerator": None,
            "denominator": None,
            "raw_pct": None,
            "value": None,
            "fraction": None,
            "meets_limit": None,
        }
    if any(_is_row_pending(r, "numerator", as_of) for r in sec_reps if r is not None):
        return {
            "report_ids": sec_ids,
            "status": "pending",
            "numerator": None,
            "denominator": None,
            "raw_pct": None,
            "value": None,
            "fraction": None,
            "meets_limit": None,
        }
    sec_num = sum(int(r["numerator"]) for r in sec_reps if r is not None)
    sec_den = sum(int(r["denominator"]) for r in sec_reps if r is not None)
    if sec_den == 0:
        return {
            "report_ids": sec_ids,
            "status": "unavailable",
            "numerator": sec_num,
            "denominator": 0,
            "raw_pct": None,
            "value": None,
            "fraction": None,
            "meets_limit": None,
        }
    pct_frac = Fraction(100 * sec_num, sec_den)
    raw_pct = float(pct_frac)
    return {
        "report_ids": sec_ids,
        "status": "confirmed",
        "numerator": sec_num,
        "denominator": sec_den,
        "raw_pct": raw_pct,
        "value": round(raw_pct, 2),
        "fraction": pct_frac,
        "meets_limit": eval_fraction_operator(pct_frac, sec_op, sec_limit),
    }


def recompute_candidate(
    bundle: DatasetBundle,
    req: dict[str, str],
    scope_id: str,
    ad_id: str,
    per_ad_contribution_override: dict[str, tuple[float, bool]] | None = None,
    extra_secondary_specs: list[tuple[str, float, str, str | None]] | None = None,
    block_mode: bool = False,
) -> RecomputedCandidate | None:
    """Independently recompute primary & secondary metrics for (scope_id, ad_id)."""
    as_of = req["as_of"]
    deliveries = get_visible_deliveries(bundle, scope_id, ad_id, as_of)
    if not deliveries:
        return None

    delivery_ids = [d["delivery_id"] for d in deliveries]
    success_event = req["success_event"]
    sec_metric = req["secondary_metric"]
    sec_op = req["secondary_operator"]
    sec_limit = float(req["secondary_limit_pct"])
    objective = req["objective"]

    out_reps = [get_latest_outcome_report(bundle, did, success_event, as_of) for did in delivery_ids]
    sec_reps = [get_latest_secondary_report(bundle, did, sec_metric, as_of) for did in delivery_ids]
    pooling_ok, pooling_reason = check_delivery_pooling(bundle, delivery_ids, out_reps, as_of)

    gov_limit = get_governing_ad_limit(bundle, scope_id, ad_id, as_of)
    gov_limit_id = gov_limit["limit_id"] if gov_limit else None
    gov_limit_usd = (
        float(gov_limit["max_spend_usd"])
        if gov_limit and gov_limit["max_spend_usd"] is not None
        else None
    )
    rem_cap = (
        int(gov_limit["remaining_capacity"])
        if gov_limit and gov_limit["remaining_capacity"] is not None
        else None
    )

    total_spend = round(sum(float(d["spend_usd"]) for d in deliveries), 6)
    notes: list[str] = []

    # Outcome / Primary recomputation
    out_ids = [r["report_id"] for r in out_reps if r is not None]
    primary_status: str
    qual_outcomes: int | None = None
    if not pooling_ok:
        primary_status = "unavailable"
    elif any(r is None for r in out_reps):
        primary_status = "unavailable"
        if any(has_all_outcome_rows_excluded(bundle, did, success_event, as_of) for did in delivery_ids):
            notes.append("VIS-03 excluded all visible outcome_reports rows as non-qualifying exports")
    elif any(_is_row_pending(r, "count", as_of) for r in out_reps if r is not None):
        primary_status = "pending"
    elif any(
        PARTIAL_WINDOW_RE.search((r.get("measurement_definition") or ""))
        for r in out_reps
        if r is not None
    ):
        primary_status = "partial_window"
        qual_outcomes = sum(int(r["count"]) for r in out_reps if r is not None)
    else:
        primary_status = "confirmed"
        qual_outcomes = sum(int(r["count"]) for r in out_reps if r is not None)

    # Resolve contribution & incentive for net_value (MET-01 / MET-07)
    inc_raw = req.get("incentive_cost_usd", "").strip()
    incentive = float(inc_raw) if inc_raw else 0.0
    ov_raw = req.get("outcome_value_usd", "").strip()
    val_per_outcome: float | None = float(ov_raw) if ov_raw else None
    if per_ad_contribution_override and ad_id in per_ad_contribution_override:
        val_per_outcome, already_net = per_ad_contribution_override[ad_id]
        if already_net:
            incentive = 0.0
    elif val_per_outcome is None and gov_limit is not None:
        r_val, r_net = _extract_reason_contribution(gov_limit.get("reason", ""))
        val_per_outcome = r_val
        if r_net:
            incentive = 0.0

    primary_value: float | None = None
    per_dollar: float | None = None

    if primary_status == "confirmed" and qual_outcomes is not None:
        if objective == "cost_per_outcome":
            if qual_outcomes == 0:
                primary_status = "unavailable"
                primary_value = None
            else:
                primary_value = round(total_spend / qual_outcomes, 2)
                if total_spend > 0:
                    per_dollar = qual_outcomes / total_spend
        elif objective == "max_confirmed_outcomes":
            primary_value = float(qual_outcomes)
            if total_spend > 0:
                per_dollar = qual_outcomes / total_spend
        elif objective == "net_value":
            if val_per_outcome is not None:
                net_val = qual_outcomes * (val_per_outcome - incentive) - total_spend
                primary_value = round(net_val, 2)
                if total_spend > 0:
                    per_dollar = net_val / total_spend
            else:
                primary_status = "unavailable"
                primary_value = None

    # Block price & EXT-03 floor projection
    block_price_usd: float | None = None
    block_price_disagreement: str | None = None
    projected_outcomes: int | None = None
    projected_primary_value: float | None = None
    if block_mode:
        block_price_usd, block_price_disagreement = resolve_block_price(
            gov_limit, float(req["budget_usd"])
        )
        if (
            block_price_usd is not None
            and primary_status == "confirmed"
            and qual_outcomes is not None
            and total_spend > 0
        ):
            projected_outcomes, projected_primary_value = compute_floor_projection(
                block_price_usd,
                total_spend,
                qual_outcomes,
                objective,
                val_per_outcome,
                incentive,
            )

    # Secondary recomputation (CSV metric + any extra MET-04/ELIG-10 metrics)
    sec_eval = _eval_secondary_metric_rows(sec_reps, sec_op, sec_limit, as_of, pooling_ok)
    extra_sec_results: list[dict[str, Any]] = []
    for ex_op, ex_limit, ex_scope_lvl, ex_metric_hint in extra_secondary_specs or []:
        target_metric = ex_metric_hint or sec_metric
        ex_reps = (
            sec_reps
            if target_metric == sec_metric
            else [get_latest_secondary_report(bundle, did, target_metric, as_of) for did in delivery_ids]
        )
        ex_eval = _eval_secondary_metric_rows(ex_reps, ex_op, ex_limit, as_of, pooling_ok)
        ex_eval["metric"] = target_metric
        ex_eval["operator"] = ex_op
        ex_eval["limit_pct"] = ex_limit
        ex_eval["scope_level"] = ex_scope_lvl
        extra_sec_results.append(ex_eval)

    return RecomputedCandidate(
        scope_id=scope_id,
        ad_id=ad_id,
        visible_delivery_ids=delivery_ids,
        pooling_allowed=pooling_ok,
        pooling_reason=pooling_reason,
        spend_usd=round(total_spend, 2),
        qualifying_outcomes=qual_outcomes,
        outcome_report_ids=out_ids,
        secondary_report_ids=sec_eval["report_ids"],
        governing_limit_id=gov_limit_id,
        governing_limit_usd=gov_limit_usd,
        remaining_capacity=rem_cap,
        primary_name=objective,
        primary_value=primary_value,
        primary_status=primary_status,
        secondary_name=sec_metric,
        secondary_value=sec_eval["value"],
        secondary_numerator=sec_eval["numerator"],
        secondary_denominator=sec_eval["denominator"],
        secondary_raw_pct=sec_eval["raw_pct"],
        secondary_status=sec_eval["status"],
        secondary_operator=sec_op,
        secondary_limit_pct=sec_limit,
        meets_limit=sec_eval["meets_limit"],
        per_dollar_score=per_dollar,
        secondary_fraction=sec_eval["fraction"],
        extra_secondary_results=extra_sec_results,
        block_price_usd=block_price_usd,
        block_price_disagreement=block_price_disagreement,
        projected_outcomes=projected_outcomes,
        projected_primary_value=projected_primary_value,
        notes=notes,
    )


def recompute_all_case_candidates(
    bundle: DatasetBundle,
    req: dict[str, str],
    per_ad_contribution_override: dict[str, tuple[float, bool]] | None = None,
    extra_secondary_specs: list[tuple[str, float, str, str | None]] | None = None,
    block_mode: bool = False,
) -> dict[tuple[str, str], RecomputedCandidate]:
    """Recompute all (scope_id, ad_id) candidates in eligible client scopes for this case."""
    case_id = req["case_id"]
    campaign_id = req["campaign_id"]
    out: dict[tuple[str, str], RecomputedCandidate] = {}

    for scope in bundle.scopes_by_case.get(case_id, []):
        if scope["eligible"] != 1:
            continue
        scope_id = scope["scope_id"]
        seen_ads = {
            d["ad_id"]
            for d in bundle.deliveries_by_scope.get(scope_id, [])
            if d["delivery_date"] <= req["as_of"]
        }
        for ad_id in sorted(seen_ads):
            ad = bundle.ads_by_id.get(ad_id)
            if ad is None or ad["ad_source"] != "campaign" or ad["campaign_id"] != campaign_id:
                continue
            cand = recompute_candidate(
                bundle,
                req,
                scope_id,
                ad_id,
                per_ad_contribution_override=per_ad_contribution_override,
                extra_secondary_specs=extra_secondary_specs,
                block_mode=block_mode,
            )
            if cand is not None:
                out[(scope_id, ad_id)] = cand
    return out
