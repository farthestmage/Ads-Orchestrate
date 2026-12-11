"""Reasoning checks R1-R7."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from datetime import date, timedelta
from fractions import Fraction
from typing import Any

from .checks_decision import match_bundle_options
from .loader import DatasetBundle
from .models import CheckResult
from .switches import DetectedSwitches
from .visibility import (
    POOL_DEFINITION_FLAG,
    RecomputedCandidate,
    _extract_reason_contribution,
    check_delivery_pooling,
    get_governing_ad_limit,
    get_latest_outcome_report,
    get_latest_secondary_report,
    recompute_candidate,
)

# Match metric-like numbers for R2: $, %, percent, percentage points, or "X per ..."
_DOLLAR_RE = re.compile(r"\$\s*(\d+(?:,\d{3})*(?:\.\d+)?)")
_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:%|percent\b|percentage\s+points?\b)", re.IGNORECASE)
_PER_RATE_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s+per\s+(?:\$?100|order|outcome|claim|download|unit|review|pickup|lead|drive|booking|install|workflow|household|start)",
    re.IGNORECASE,
)
_TS_RANGE_RE = re.compile(
    r"^\s*(\d{1,2}):(\d{2}(?:\.\d+)?)\s*[-–—]\s*(\d{1,2}):(\d{2}(?:\.\d+)?)\s*$"
)


def _close(a: float | None, b: float | None, tol: float = 0.01) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    return abs(float(a) - float(b)) <= tol + 1e-9


def _norm_text(s: str) -> str:
    return (
        s.replace("“", '"')
        .replace("”", '"')
        .replace("’", "'")
        .replace("‘", "'")
        .replace("–", "-")
        .replace("—", "-")
    )


def check_r1_decision_metrics(
    bundle: DatasetBundle,
    req: dict[str, str],
    parsed: dict[str, Any],
    candidates: dict[tuple[str, str], RecomputedCandidate],
    block_mode: bool = False,
    sw: DetectedSwitches | None = None,
) -> CheckResult:
    """R1 [FAIL]: Recompute every pair in decision_metrics_json; every funded pair must appear."""
    errors: list[str] = []
    dm_list = parsed["decision_metrics_json"]

    projected_legs = defaultdict(lambda: (Fraction(0), 0))
    if sw and sw.bundle_mode:
        for option in match_bundle_options(bundle, req, parsed, sw):
            for leg in option.legs:
                pair = (leg.scope_id, leg.ad_id)
                spend, outcomes = projected_legs[pair]
                projected_legs[pair] = spend + Fraction(str(leg.spend_usd)), outcomes + leg.projected_outcomes

    listed_pairs: set[tuple[str, str]] = set()
    for idx, dm in enumerate(dm_list):
        ad_id = dm["ad_variant_id"]
        scope_id = dm["scope"]["scope_id"]
        listed_pairs.add((scope_id, ad_id))

        cand = candidates.get((scope_id, ad_id))
        if cand is None:
            cand = recompute_candidate(
                bundle,
                req,
                scope_id,
                ad_id,
                per_ad_contribution_override=sw.per_ad_contributions if sw else None,
                extra_secondary_specs=sw.extra_secondary_caps if sw else None,
                block_mode=block_mode,
            )
        if cand is None:
            errors.append(f"decision_metrics_json[{idx}] ({scope_id}, {ad_id}) has no visible delivery")
            continue

        pri = dm["primary"]
        sec = dm["secondary"]

        if pri.get("name") != cand.primary_name:
            errors.append(
                f"({scope_id}, {ad_id}) primary.name={pri.get('name')!r} != {cand.primary_name!r}"
            )

        is_projected = block_mode and pri.get("status") == "projected"
        pair = (scope_id, ad_id)
        if pair in projected_legs:
            projected_spend, projected_outcomes = projected_legs[pair]
            projected_value = projected_outcomes
            if req["objective"] == "net_value":
                incentive = Fraction(req.get("incentive_cost_usd") or "0")
                value = req.get("outcome_value_usd") or None
                if ad_id in sw.per_ad_contributions:
                    value, already_net = sw.per_ad_contributions[ad_id]
                    if already_net:
                        incentive = Fraction(0)
                elif value is None:
                    limit = get_governing_ad_limit(bundle, scope_id, ad_id, req["as_of"]) or {}
                    value, already_net = _extract_reason_contribution(limit.get("reason") or "")
                    if already_net:
                        incentive = Fraction(0)
                projected_value = (
                    round(projected_outcomes * (Fraction(str(value)) - incentive) - projected_spend, 2)
                    if value is not None else None
                )
            if dm.get("spend_usd") is None or Fraction(str(dm["spend_usd"])) != projected_spend:
                errors.append(f"{pair} projected spend_usd={dm.get('spend_usd')} != {float(projected_spend)}")
            if dm.get("qualifying_outcomes") != projected_outcomes:
                errors.append(f"{pair} projected qualifying_outcomes={dm.get('qualifying_outcomes')} != {projected_outcomes}")
            if pri.get("status") != "projected" or not _close(pri.get("value"), projected_value):
                errors.append(f"{pair} expected projected primary.value={projected_value}, got {pri.get('status')} {pri.get('value')}")
        elif is_projected:
            if (
                cand.block_price_usd is not None
                and "spend_usd" in dm
                and dm["spend_usd"] is not None
                and not _close(float(dm["spend_usd"]), cand.block_price_usd, tol=0.01)
            ):
                errors.append(
                    f"({scope_id}, {ad_id}) projected spend_usd={dm['spend_usd']} != {cand.block_price_usd}"
                )
            if (
                cand.projected_outcomes is not None
                and "qualifying_outcomes" in dm
                and dm["qualifying_outcomes"] is not None
                and int(dm["qualifying_outcomes"]) != cand.projected_outcomes
            ):
                errors.append(
                    f"({scope_id}, {ad_id}) projected qualifying_outcomes={dm['qualifying_outcomes']} != {cand.projected_outcomes}"
                )
            if cand.projected_primary_value is not None and not _close(
                None if pri.get("value") is None else float(pri["value"]),
                cand.projected_primary_value,
                tol=0.01,
            ):
                errors.append(
                    f"({scope_id}, {ad_id}) projected primary.value={pri.get('value')} != {cand.projected_primary_value}"
                )
        else:
            if "spend_usd" in dm and dm["spend_usd"] is not None:
                if not _close(float(dm["spend_usd"]), cand.spend_usd, tol=0.01):
                    errors.append(
                        f"({scope_id}, {ad_id}) spend_usd={dm['spend_usd']} != {cand.spend_usd}"
                    )
            if "qualifying_outcomes" in dm and dm["qualifying_outcomes"] is not None:
                if cand.qualifying_outcomes is None or int(dm["qualifying_outcomes"]) != cand.qualifying_outcomes:
                    errors.append(
                        f"({scope_id}, {ad_id}) qualifying_outcomes={dm['qualifying_outcomes']} != {cand.qualifying_outcomes}"
                    )
            if pri.get("status") != cand.primary_status:
                errors.append(
                    f"({scope_id}, {ad_id}) primary.status={pri.get('status')!r} != {cand.primary_status!r}"
                )
            if not _close(
                None if pri.get("value") is None else float(pri["value"]),
                cand.primary_value,
                tol=0.01,
            ):
                errors.append(
                    f"({scope_id}, {ad_id}) primary.value={pri.get('value')} != {cand.primary_value}"
                )

        if sec.get("name") != cand.secondary_name:
            errors.append(
                f"({scope_id}, {ad_id}) secondary.name={sec.get('name')!r} != {cand.secondary_name!r}"
            )
        if sec.get("operator") != cand.secondary_operator:
            errors.append(
                f"({scope_id}, {ad_id}) secondary.operator={sec.get('operator')!r} != {cand.secondary_operator!r}"
            )
        if not _close(
            None if sec.get("limit") is None else float(sec["limit"]),
            cand.secondary_limit_pct,
            tol=0.01,
        ):
            errors.append(
                f"({scope_id}, {ad_id}) secondary.limit={sec.get('limit')} != {cand.secondary_limit_pct}"
            )
        if sec.get("status") != cand.secondary_status:
            errors.append(
                f"({scope_id}, {ad_id}) secondary.status={sec.get('status')!r} != {cand.secondary_status!r}"
            )
        if not _close(
            None if sec.get("value") is None else float(sec["value"]),
            cand.secondary_value,
            tol=0.01,
        ):
            errors.append(
                f"({scope_id}, {ad_id}) secondary.value={sec.get('value')} != {cand.secondary_value}"
            )
        if sec.get("meets_limit") is not cand.meets_limit:
            errors.append(
                f"({scope_id}, {ad_id}) secondary.meets_limit={sec.get('meets_limit')} != {cand.meets_limit}"
            )
        if "numerator" in sec and sec["numerator"] is not None:
            if cand.secondary_numerator is None or int(sec["numerator"]) != cand.secondary_numerator:
                errors.append(
                    f"({scope_id}, {ad_id}) secondary.numerator={sec['numerator']} != {cand.secondary_numerator}"
                )
        if "denominator" in sec and sec["denominator"] is not None:
            if cand.secondary_denominator is None or int(sec["denominator"]) != cand.secondary_denominator:
                errors.append(
                    f"({scope_id}, {ad_id}) secondary.denominator={sec['denominator']} != {cand.secondary_denominator}"
                )

    for alloc in parsed["allocations_json"]:
        pair = (alloc["scope"]["scope_id"], alloc["ad_variant_id"])
        if pair not in listed_pairs:
            errors.append(f"Funded pair {pair} missing from decision_metrics_json")

    if errors:
        return CheckResult(
            code="R1",
            pillar="R",
            severity="FAIL",
            reason="; ".join(errors[:3]),
            details={"all_errors": errors},
        )
    return CheckResult(
        code="R1",
        pillar="R",
        severity="PASS",
        reason=f"Recomputed {len(dm_list)} decision_metrics entries within 0.01 tolerance",
    )


def _collect_traceable_metric_numbers(
    bundle: DatasetBundle,
    req: dict[str, str],
    parsed: dict[str, Any],
    candidates: dict[tuple[str, str], RecomputedCandidate],
    sw: DetectedSwitches,
) -> set[float]:
    """Collect all valid raw and recomputed metric numbers for R2 tracing."""
    nums: set[float] = set()

    def add(v: float | int | None) -> None:
        if v is not None and math.isfinite(float(v)):
            nums.add(round(float(v), 4))
            nums.add(round(float(v), 2))
            nums.add(round(float(v), 1))
            nums.add(float(round(float(v))))

    add(float(req["budget_usd"]))
    add(float(req["secondary_limit_pct"]))
    add(float(parsed["unallocated_budget_usd"]))
    if req.get("outcome_value_usd", "").strip():
        add(float(req["outcome_value_usd"]))
    if req.get("incentive_cost_usd", "").strip():
        add(float(req["incentive_cost_usd"]))

    for a in parsed["allocations_json"]:
        add(float(a["allocation_usd"]))
    add(sum(float(a["allocation_usd"]) for a in parsed["allocations_json"]))

    for _, pct, _, _ in sw.extra_secondary_caps:
        add(pct)
    for _, cap in sw.shared_ad_group_caps:
        add(cap)
    for opt in sw.bundle_options:
        tot_sp = sum(l.spend_usd for l in opt.legs)
        tot_out = sum(l.projected_outcomes for l in opt.legs)
        add(tot_sp)
        add(tot_out)
        for l in opt.legs:
            add(l.spend_usd)
            add(l.projected_outcomes)
            if l.projected_sec_num is not None and l.projected_sec_den:
                add(100.0 * l.projected_sec_num / l.projected_sec_den)
        if opt.total_sec_num is not None and opt.total_sec_den:
            add(100.0 * opt.total_sec_num / opt.total_sec_den)
    inc_tmp = float(req["incentive_cost_usd"]) if req.get("incentive_cost_usd", "").strip() else 0.0
    for val_c, already_net in sw.per_ad_contributions.values():
        add(val_c)
        if not already_net:
            add(val_c - inc_tmp)
    for slot in sw.test_slots:
        add(float(slot.cost))
        add(float(abs(slot.cost - Fraction(str(parsed["unallocated_budget_usd"])))))
    for crop_m in re.finditer(r"\btop\s+(\d+)%\s+of\s+(?:(?:the|its)\s+)?(?:image|height)", req["question"], re.I):
        add(float(crop_m.group(1)))
    for sc in bundle.scopes_by_case.get(req["case_id"], []):
        for d in bundle.deliveries_by_scope.get(sc["scope_id"], []):
            if d["delivery_date"] <= req["as_of"]:
                lim = get_governing_ad_limit(bundle, sc["scope_id"], d["ad_id"], req["as_of"])
                if lim and lim.get("reason"):
                    for crop_m in re.finditer(r"\btop\s+(\d+)%\s+of\s+(?:(?:the|its)\s+)?(?:image|height)", lim["reason"], re.I):
                        add(float(crop_m.group(1)))
    if sw.test_prices:
        arm_c = sw.test_prices["arm_cost_usd"]
        n_arms = sw.test_prices["num_arms"]
        fee = sw.test_prices["one_time_fee_usd"]
        est = n_arms * arm_c + fee
        unalloc = float(parsed["unallocated_budget_usd"])
        add(arm_c)
        add(fee)
        add(est)
        add(unalloc)
        add(abs(est - unalloc))
        add(unalloc / n_arms)

    sec_limit = float(req["secondary_limit_pct"])
    sec_op = req["secondary_operator"]
    ov_raw = req.get("outcome_value_usd", "").strip()
    inc_raw = req.get("incentive_cost_usd", "").strip()
    incentive = float(inc_raw) if inc_raw else 0.0
    ov = float(ov_raw) if ov_raw else None

    # Include all case scopes (eligible + ineligible) and peer deliveries if requested
    all_case_cands: list[RecomputedCandidate] = list(candidates.values())
    for scope in bundle.scopes_by_case.get(req["case_id"], []):
        if scope["max_spend_usd"] is not None:
            add(float(scope["max_spend_usd"]))
        if scope["eligible"] == 0:
            for d in bundle.deliveries_by_scope.get(scope["scope_id"], []):
                if d["delivery_date"] <= req["as_of"]:
                    c = recompute_candidate(
                        bundle,
                        req,
                        scope["scope_id"],
                        d["ad_id"],
                        per_ad_contribution_override=sw.per_ad_contributions,
                        extra_secondary_specs=sw.extra_secondary_caps,
                        block_mode=sw.block_mode,
                    )
                    if c is not None:
                        all_case_cands.append(c)
        # Also include individual delivery spends/outcomes/rates (for non-pooled breakdowns e.g. case_06)
        for d in bundle.deliveries_by_scope.get(scope["scope_id"], []):
            if d["delivery_date"] <= req["as_of"]:
                add(float(d["spend_usd"]))
                did = d["delivery_id"]
                orow = get_latest_outcome_report(bundle, did, req["success_event"], req["as_of"])
                if orow and orow["count"] is not None:
                    cnt = int(orow["count"])
                    add(cnt)
                    if cnt > 0:
                        add(float(d["spend_usd"]) / cnt)
                    if float(d["spend_usd"]) > 0:
                        add(100.0 * cnt / float(d["spend_usd"]))
                srow = get_latest_secondary_report(bundle, did, req["secondary_metric"], req["as_of"])
                if srow and srow["numerator"] is not None and srow["denominator"]:
                    add(100.0 * int(srow["numerator"]) / int(srow["denominator"]))
                lim = get_governing_ad_limit(bundle, scope["scope_id"], d["ad_id"], req["as_of"])
                if lim and lim["max_spend_usd"] is not None:
                    add(float(lim["max_spend_usd"]))

    # Video segment metrics (EXT-11)
    for d in bundle.deliveries_by_id.values():
        scope = bundle.scopes_by_id.get(d["scope_id"])
        if scope and scope["case_id"] == req["case_id"] and d["delivery_date"] <= req["as_of"]:
            for seg in bundle.video_segments_by_delivery.get(d["delivery_id"], []):
                if seg["reported_on"] <= req["as_of"] and seg["playbacks_at_start"] > 0 and seg["cta_clicks"] is not None:
                    add(100.0 * seg["cta_clicks"] / seg["playbacks_at_start"])

    # Candidate metrics + EXT-01, EXT-03, EXT-04, EXT-07
    funded_pairs = {(a["scope"]["scope_id"], a["ad_variant_id"]) for a in parsed["allocations_json"]}
    funded_cands = [candidates[p] for p in funded_pairs if p in candidates]

    for c in all_case_cands:
        add(c.spend_usd)
        add(c.qualifying_outcomes)
        add(c.primary_value)
        add(c.per_dollar_score)
        add(c.secondary_value)
        add(c.secondary_raw_pct)
        add(c.governing_limit_usd)
        add(c.block_price_usd)
        add(c.projected_outcomes)
        add(c.projected_primary_value)
        for ex in c.extra_secondary_results:
            add(ex.get("value"))
            add(ex.get("raw_pct"))
        if c.qualifying_outcomes is not None and c.spend_usd > 0:
            # EXT-04 per $100
            add(100.0 * c.qualifying_outcomes / c.spend_usd)
            # EXT-03 projected at budget and at scope/ad limits
            for B in [float(req["budget_usd"]), c.governing_limit_usd]:
                if B is not None and B > 0:
                    proj_o = math.floor(B * c.qualifying_outcomes / c.spend_usd)
                    add(proj_o)
                    if ov is not None:
                        add(proj_o * (ov - incentive) - B)
        if ov is not None and c.qualifying_outcomes is not None:
            # Net value impact of reversing 1 credited order (EXT / case_27)
            unit_net = ov - incentive
            add(unit_net)
            add(ov)
            add((c.qualifying_outcomes - 1) * unit_net - c.spend_usd)
            if c.primary_value is not None:
                add(abs(c.primary_value - ((c.qualifying_outcomes - 1) * unit_net - c.spend_usd)))
        if c.secondary_numerator is not None and c.secondary_denominator:
            n0, d0 = c.secondary_numerator, c.secondary_denominator
            pct0 = 100.0 * n0 / d0
            # EXT-01 cushion, stress test +1/+2/+3, max tolerable
            add(abs(sec_limit - pct0))
            for k in (1, 2, 3):
                add(100.0 * (n0 + k) / d0)
            if sec_op == "<=":
                n_max = math.floor(sec_limit / 100.0 * d0)
                add(n_max)
                add(n_max - n0)
                add(100.0 * n_max / d0)

    # Combined funded rollout totals (spend, outcomes, pooled secondary rate, avg cost/outcome)
    if funded_cands:
        tot_s = sum(c.spend_usd for c in funded_cands)
        tot_o = sum(c.qualifying_outcomes or 0 for c in funded_cands)
        add(tot_s)
        add(tot_o)
        if tot_o > 0:
            add(tot_s / tot_o)
        tot_n = sum(c.secondary_numerator or 0 for c in funded_cands)
        tot_d = sum(c.secondary_denominator or 0 for c in funded_cands)
        if tot_d > 0:
            add(100.0 * tot_n / tot_d)

    # Completed ab_test arms + relative lifts
    for cid_ab, ab_rows in bundle.ab_tests_by_id.items():
        if any(r["reported_on"] > req["as_of"] for r in ab_rows):
            continue
        arm_deliveries = {r["delivery_id"] for r in ab_rows}
        if not any(
            (d := bundle.deliveries_by_id.get(did)) is not None
            and (sc := bundle.scopes_by_id.get(d["scope_id"])) is not None
            and sc["case_id"] == req["case_id"]
            for did in arm_deliveries
        ):
            continue
        arm_outcomes: list[int] = []
        for did in arm_deliveries:
            d = bundle.deliveries_by_id[did]
            add(float(d["spend_usd"]))
            orow = get_latest_outcome_report(bundle, did, req["success_event"], req["as_of"])
            if orow and orow["count"] is not None:
                o = int(orow["count"])
                arm_outcomes.append(o)
                add(o)
                if o > 0:
                    add(float(d["spend_usd"]) / o)
            srow = get_latest_secondary_report(bundle, did, req["secondary_metric"], req["as_of"])
            if srow and srow["numerator"] is not None and srow["denominator"]:
                add(100.0 * int(srow["numerator"]) / int(srow["denominator"]))
        if len(arm_outcomes) >= 2:
            for i in range(len(arm_outcomes)):
                for j in range(len(arm_outcomes)):
                    if i != j and arm_outcomes[j] > 0:
                        add(100.0 * (arm_outcomes[i] - arm_outcomes[j]) / arm_outcomes[j])
                        add(abs(arm_outcomes[i] - arm_outcomes[j]))

    # Cross-candidate outcome/rate differences (e.g. percentage-point gaps)
    for i in range(len(all_case_cands)):
        for j in range(i + 1, len(all_case_cands)):
            ci, cj = all_case_cands[i], all_case_cands[j]
            if ci.primary_value is not None and cj.primary_value is not None:
                add(abs(ci.primary_value - cj.primary_value))
            if ci.secondary_raw_pct is not None and cj.secondary_raw_pct is not None:
                add(abs(ci.secondary_raw_pct - cj.secondary_raw_pct))
            if ci.qualifying_outcomes and cj.qualifying_outcomes:
                add(100.0 * (ci.qualifying_outcomes - cj.qualifying_outcomes) / cj.qualifying_outcomes)
                add(100.0 * (cj.qualifying_outcomes - ci.qualifying_outcomes) / ci.qualifying_outcomes)

    return nums


def _extract_metric_numbers(text: str) -> list[tuple[float, str]]:
    found: list[tuple[float, str]] = []
    for m in _DOLLAR_RE.finditer(text):
        found.append((float(m.group(1).replace(",", "")), m.group(0)))
    for m in _PCT_RE.finditer(text):
        found.append((float(m.group(1)), m.group(0)))
    for m in _PER_RATE_RE.finditer(text):
        found.append((float(m.group(1)), m.group(0)))
    return found


def check_r2_text_number_tracing(
    bundle: DatasetBundle,
    req: dict[str, str],
    parsed: dict[str, Any],
    candidates: dict[tuple[str, str], RecomputedCandidate],
    sw: DetectedSwitches,
) -> CheckResult:
    """R2 [FLAG]: Metric-like numbers ($, %, 'per') in rationale/finding must trace to recomputed quantities."""
    valid_nums = _collect_traceable_metric_numbers(bundle, req, parsed, candidates, sw)
    texts = [parsed["rationale"]] + [
        c.get("finding", "") for c in parsed["comparisons_json"] if c.get("status") == "analyzed"
    ]
    untraced: list[str] = []
    total_checked = 0
    for txt in texts:
        for val, raw_tok in _extract_metric_numbers(txt):
            total_checked += 1
            if not any(abs(val - v) <= 0.05 or (val == int(val) and round(v) == int(val) and abs(val - v) <= 0.6) for v in valid_nums):
                untraced.append(raw_tok)

    if untraced:
        return CheckResult(
            code="R2",
            pillar="R",
            severity="FLAG",
            reason=f"Untraced metric number(s) in prose: {', '.join(untraced[:4])}",
        )
    return CheckResult(
        code="R2",
        pillar="R",
        severity="PASS",
        reason=f"All {total_checked} metric-like numbers in rationale/finding trace to recomputed quantities",
    )


def check_r3_analyzed_comparisons(
    bundle: DatasetBundle, req: dict[str, str], parsed: dict[str, Any]
) -> CheckResult:
    """R3 [FAIL]: Analyzed comparison matches ab_tests, as_of cutoff, arms, varied/held_fixed, and recomputed finding metrics."""
    as_of = req["as_of"]
    errors: list[str] = []

    for idx, cmp_obj in enumerate(parsed["comparisons_json"]):
        if cmp_obj.get("status") != "analyzed":
            continue
        cid = cmp_obj.get("comparison_id")
        if not cid or cid not in bundle.ab_tests_by_id:
            errors.append(f"comparisons_json[{idx}] unknown comparison_id {cid!r}")
            continue
        ab_rows = bundle.ab_tests_by_id[cid]
        if any(r["reported_on"] > as_of for r in ab_rows):
            errors.append(f"{cid} dated after {as_of}")
            continue

        db_arms = sorted({r["arm_id"] for r in ab_rows})
        if sorted(cmp_obj.get("arms", [])) != db_arms:
            errors.append(f"{cid} arms {cmp_obj.get('arms')} != DB {db_arms}")

        # Check varied/held_fixed consistency with DB changed_element / held_fixed
        changed_txt = " ".join(r["changed_element"].lower() for r in ab_rows)
        fixed_txt = " ".join(r["held_fixed"].lower() for r in ab_rows)
        varied_list = [v.lower() for v in cmp_obj.get("varied", [])]
        if not varied_list:
            errors.append(f"{cid} varied list is empty")
        else:
            # Verify no varied item is contradicted by changed_element being completely unrelated
            # and verify multi-element changes in DB aren't denied by held_fixed
            for hf in cmp_obj.get("held_fixed", []):
                hf_low = hf.lower()
                if hf_low in ("flavor", "cup count") and hf_low in changed_txt and hf_low not in fixed_txt:
                    errors.append(f"{cid} held_fixed includes changed element {hf!r}")

        # Recompute arm metrics (pooling arm deliveries only if POOL-01 permits)
        arm_metrics: dict[str, tuple[float, int | None, float | None, bool | None]] = {}
        valid_arm_nums: set[float] = set()
        for arm_id in db_arms:
            dids = [r["delivery_id"] for r in ab_rows if r["arm_id"] == arm_id]
            out_reps = [
                get_latest_outcome_report(bundle, did, req["success_event"], as_of) for did in dids
            ]
            sec_reps = [
                get_latest_secondary_report(bundle, did, req["secondary_metric"], as_of)
                for did in dids
            ]
            pool_ok, _ = check_delivery_pooling(bundle, dids, out_reps, as_of)
            if not pool_ok and len(dids) > 1:
                continue
            sp = sum(float(bundle.deliveries_by_id[did]["spend_usd"]) for did in dids)
            valid_arm_nums.add(round(sp, 2))
            if all(r is not None and r["count"] is not None for r in out_reps):
                o_tot = sum(int(r["count"]) for r in out_reps if r is not None)
                valid_arm_nums.add(float(o_tot))
                if o_tot > 0:
                    valid_arm_nums.add(round(sp / o_tot, 2))
            else:
                o_tot = None
            if all(r is not None and r["numerator"] is not None and r["denominator"] for r in sec_reps):
                n_tot = sum(int(r["numerator"]) for r in sec_reps if r is not None)
                d_tot = sum(int(r["denominator"]) for r in sec_reps if r is not None)
                pct = round(100.0 * n_tot / d_tot, 2) if d_tot > 0 else None
                if pct is not None:
                    valid_arm_nums.add(pct)
            else:
                pct = None
            arm_metrics[arm_id] = (sp, o_tot, pct, None)

        # Also allow secondary_limit_pct and pairwise outcome lifts in finding
        valid_arm_nums.add(round(float(req["secondary_limit_pct"]), 2))
        o_vals = [m[1] for m in arm_metrics.values() if m[1] is not None]
        if len(o_vals) == 2 and min(o_vals) > 0:
            valid_arm_nums.add(round(100.0 * abs(o_vals[0] - o_vals[1]) / min(o_vals), 2))

        finding = cmp_obj.get("finding", "")
        for val, raw_tok in _extract_metric_numbers(finding):
            if not any(abs(val - v) <= 0.05 or (val == int(val) and abs(val - v) <= 0.6) for v in valid_arm_nums):
                errors.append(f"{cid} finding metric {raw_tok} does not match arm recomputation")

    if errors:
        return CheckResult(code="R3", pillar="R", severity="FAIL", reason="; ".join(errors[:3]))
    return CheckResult(
        code="R3",
        pillar="R",
        severity="PASS",
        reason="All analyzed comparisons match ab_tests and recomputed arm metrics",
    )


def check_r4_pooling_compliance(
    bundle: DatasetBundle, req: dict[str, str], parsed: dict[str, Any]
) -> CheckResult:
    """R4: reject pooled performance from blocked arms and flag compatible wording differences."""
    as_of = req["as_of"]
    errors: list[str] = []
    flags: set[str] = set()

    def check_group(deliveries: list[str]) -> tuple[bool, str | None]:
        reports = [
            get_latest_outcome_report(bundle, did, req["success_event"], as_of) for did in deliveries
        ]
        allowed, reason = check_delivery_pooling(bundle, deliveries, reports, as_of)
        if allowed and reason and POOL_DEFINITION_FLAG in reason:
            flags.add(reason.split(". ", 1)[-1])
        return allowed, reason

    for dm in parsed["decision_metrics_json"]:
        sid, aid = dm["scope"]["scope_id"], dm["ad_variant_id"]
        deliveries = [
            d["delivery_id"] for d in bundle.deliveries_by_scope_ad.get((sid, aid), [])
            if d["delivery_date"] <= as_of
        ]
        allowed, reason = check_group(deliveries)
        if not allowed and any(value is not None for value in (
            dm.get("qualifying_outcomes"), dm["primary"].get("value"),
            dm["secondary"].get("value"), dm["secondary"].get("meets_limit"),
            dm["secondary"].get("numerator"), dm["secondary"].get("denominator"),
        )):
            errors.append(f"Reported performance for blocked pool ({sid}, {aid}): {reason}")

    for cmp_obj in parsed["comparisons_json"]:
        if cmp_obj.get("status") != "analyzed":
            continue
        cid = cmp_obj.get("comparison_id")
        rows = [
            row for row in bundle.ab_tests_by_id.get(cid, [])
            if row["reported_on"] <= as_of and bundle.deliveries_by_id[row["delivery_id"]]["delivery_date"] <= as_of
        ]
        finding = cmp_obj.get("finding", "")
        for arm_id in sorted({row["arm_id"] for row in rows}):
            deliveries = list(dict.fromkeys(row["delivery_id"] for row in rows if row["arm_id"] == arm_id))
            allowed, reason = check_group(deliveries)
            if allowed:
                continue
            section = re.search(
                rf"\b{re.escape(arm_id)}\b(?:\s*\[[^\]]*\])?\s*:\s*([^;]+)", finding, re.I
            )
            if section and re.search(
                r"(?:primary|secondary|outcomes)\s*=\s*(?:\$?\s*-?\d)", section[1], re.I
            ):
                errors.append(f"{cid} {arm_id} reports pooled performance: {reason}")
            elif not re.search(r"not[_ -]pooled|pooling blocked|cannot pool|unavailable|pending|still open", finding, re.I):
                total = sum(float(bundle.deliveries_by_id[did]["spend_usd"]) for did in deliveries)
                if any(_close(value, total, 0.05) for value, _ in _extract_metric_numbers(finding)):
                    errors.append(f"{cid} {arm_id} presents blocked pooled spend: {reason}")

    if errors:
        return CheckResult("R4", "R", "FAIL", "; ".join(errors[:3]))
    if flags:
        return CheckResult("R4", "R", "FLAG", "; ".join(sorted(flags)[:3]))
    return CheckResult("R4", "R", "PASS", "No prohibited pooling under POOL-01")


def check_r5_proposed_comparisons(
    req: dict[str, str], parsed: dict[str, Any]
) -> CheckResult:
    """R5 [FAIL/FLAG]: Proposed comparison structure, single-variable isolation, and decision_rule."""
    fails: list[str] = []
    flags: list[str] = []

    sec_limit_str = str(int(float(req["secondary_limit_pct"]))) if float(req["secondary_limit_pct"]).is_integer() else req["secondary_limit_pct"]
    sec_words = set(re.findall(r"[a-z]+", req["secondary_metric"].lower())) - {"rate", "pct", "seven", "day"}

    for idx, cmp_obj in enumerate(parsed["comparisons_json"]):
        if cmp_obj.get("status") != "proposed":
            continue
        if cmp_obj.get("comparison_id") is not None:
            fails.append(f"comparisons_json[{idx}] proposed comparison_id must be null")
        if len(cmp_obj.get("arms", [])) < 2:
            fails.append(f"comparisons_json[{idx}] proposed comparison requires >= 2 arms")
        varied = cmp_obj.get("varied", [])
        held_fixed = cmp_obj.get("held_fixed", [])
        rule = (cmp_obj.get("decision_rule") or "").strip()
        if not varied:
            fails.append(f"comparisons_json[{idx}] proposed varied is empty")
        if not held_fixed:
            fails.append(f"comparisons_json[{idx}] proposed held_fixed is empty")
        if not rule:
            fails.append(f"comparisons_json[{idx}] proposed decision_rule is empty")

        if len(varied) > 1:
            flags.append(f"comparisons_json[{idx}] varied has {len(varied)} elements (not isolated)")
        if rule:
            rule_low = rule.lower()
            has_pri = any(
                w in rule_low
                for w in ("cost", "cheaper", "lower", "net", "value", "order", "workflow", "pickup", "download", "outcome", "rate")
            )
            has_sec = (sec_limit_str in rule_low) or any(w in rule_low for w in sec_words)
            if not has_pri or not has_sec:
                flags.append(
                    f"comparisons_json[{idx}] decision_rule omits primary or secondary threshold"
                )

    if fails:
        return CheckResult(code="R5", pillar="R", severity="FAIL", reason="; ".join(fails[:3]))
    if flags:
        return CheckResult(code="R5", pillar="R", severity="FLAG", reason="; ".join(flags[:3]))
    return CheckResult(
        code="R5",
        pillar="R",
        severity="PASS",
        reason="Proposed comparisons valid and isolated",
    )


def check_r6_test_pricing_and_deadline(
    bundle: DatasetBundle,
    req: dict[str, str],
    parsed: dict[str, Any],
    sw: DetectedSwitches,
) -> CheckResult:
    """R6 [FAIL/FLAG]: Test prices/fees and deadline feasibility match EXT-05 and EXT-06."""
    fails: list[str] = []
    flags: list[str] = []
    proposed = [c for c in parsed["comparisons_json"] if c.get("status") == "proposed"]

    if sw.test_slots:
        if not proposed:
            return CheckResult("R6", "R", "FAIL", "Signed test slots require a proposed comparison")
        available = Fraction(str(parsed["unallocated_budget_usd"]))
        reported = proposed[0]
        options = []
        for slot in sw.test_slots:
            lag = slot.lag
            if lag is None:
                windows = [
                    report["window_days"] for scope in bundle.scopes_by_case.get(req["case_id"], [])
                    for delivery in bundle.deliveries_by_scope.get(scope["scope_id"], [])
                    if delivery["delivery_date"] <= req["as_of"]
                    and (report := get_latest_secondary_report(
                        bundle, delivery["delivery_id"], req["secondary_metric"], req["as_of"]
                    )) and report["window_days"] is not None
                ]
                if not windows:
                    return CheckResult("R6", "R", "FLAG", "Signed test slot lacks a visible review window")
                lag = max(windows)
            result_date = slot.start + timedelta(days=math.ceil(slot.needed / slot.rate) + lag)
            on_time = result_date <= slot.target and slot.needed <= slot.available
            options.append((slot, available >= slot.cost, on_time))
        feasible = [option for option in options if option[1] and option[2]]
        expected = sorted(feasible, key=lambda opt: (-opt[0].needed, opt[0].cost))[:1] or options
        if any(
            _close(reported.get("estimated_cost_usd"), slot.cost)
            and _close(reported.get("available_for_test_usd"), available)
            and reported.get("fits_budget") is fits_budget
            and reported.get("fits_deadline") is fits_deadline
            for slot, fits_budget, fits_deadline in expected
        ):
            return CheckResult("R6", "R", "PASS", "Signed slot price, sample inventory, budget and deadline verified")
        descriptions = [
            f"{slot.label} ${float(slot.cost):g}, fits_budget={budget}, fits_deadline={deadline}"
            for slot, budget, deadline in expected
        ]
        return CheckResult("R6", "R", "FAIL", "Expected " + " or ".join(descriptions))

    if sw.test_prices:
        if not proposed:
            fails.append("Question provides test prices but no proposed comparison emitted")
        else:
            p = proposed[0]
            expected_cost = round(
                sw.test_prices["num_arms"] * sw.test_prices["arm_cost_usd"]
                + sw.test_prices["one_time_fee_usd"],
                2,
            )
            expected_avail = round(float(parsed["unallocated_budget_usd"]), 2)
            expected_fit = expected_avail + 1e-9 >= expected_cost

            for req_key in ("estimated_cost_usd", "available_for_test_usd", "fits_budget"):
                if req_key not in p or p[req_key] is None:
                    fails.append(f"Proposed test missing required field {req_key}")
            if "estimated_cost_usd" in p and p["estimated_cost_usd"] is not None:
                if not _close(float(p["estimated_cost_usd"]), expected_cost, 0.01):
                    fails.append(
                        f"estimated_cost_usd={p['estimated_cost_usd']} != {expected_cost}"
                    )
            if "available_for_test_usd" in p and p["available_for_test_usd"] is not None:
                if not _close(float(p["available_for_test_usd"]), expected_avail, 0.01):
                    fails.append(
                        f"available_for_test_usd={p['available_for_test_usd']} != {expected_avail}"
                    )
            if "fits_budget" in p and p["fits_budget"] is not None:
                if bool(p["fits_budget"]) is not expected_fit:
                    fails.append(f"fits_budget={p['fits_budget']} != {expected_fit}")
    elif sw.price_cue_uncertain:
        flags.append("Test price cue detected in question/limits but inputs could not be parsed")

    if sw.test_deadline:
        if not proposed:
            fails.append("Question provides test deadline but no proposed comparison emitted")
        else:
            p = proposed[0]
            if "fits_deadline" not in p or p["fits_deadline"] is None:
                fails.append("Proposed test missing required field fits_deadline")
            else:
                td = sw.test_deadline
                d_days = td["delivery_days"]
                if d_days is None and td["needed_per_arm"] is not None and td["daily_rate_per_arm"]:
                    d_days = math.ceil(td["needed_per_arm"] / td["daily_rate_per_arm"])
                lag = td["reporting_lag_days"]
                if lag is None:
                    # Fallback to secondary_reports.window_days (EXT-06)
                    win_days = []
                    for sc in bundle.scopes_by_case.get(req["case_id"], []):
                        for d in bundle.deliveries_by_scope.get(sc["scope_id"], []):
                            sr = get_latest_secondary_report(
                                bundle, d["delivery_id"], req["secondary_metric"], req["as_of"]
                            )
                            if sr is not None:
                                win_days.append(int(sr["window_days"]))
                    lag = max(win_days) if win_days else 0
                if d_days is not None:
                    start_dt = date.fromisoformat(td["start_date"])
                    res_dt = start_dt + timedelta(days=d_days + lag)
                    tgt_dt = date.fromisoformat(td["target_date"])
                    sample_ok = True
                    if td["needed_per_arm"] is not None and td["available_per_arm"] is not None:
                        sample_ok = td["needed_per_arm"] <= td["available_per_arm"]
                    expected_fits_dl = (res_dt <= tgt_dt) and sample_ok
                    if bool(p["fits_deadline"]) is not expected_fits_dl:
                        fails.append(
                            f"fits_deadline={p['fits_deadline']} != {expected_fits_dl} "
                            f"(result_date={res_dt.isoformat()} vs target={tgt_dt.isoformat()})"
                        )
    elif sw.deadline_cue_uncertain:
        flags.append("Test deadline cue detected but timing inputs could not be parsed")

    if fails:
        return CheckResult(code="R6", pillar="R", severity="FAIL", reason="; ".join(fails[:3]))
    if flags:
        return CheckResult(code="R6", pillar="R", severity="FLAG", reason="; ".join(flags[:3]))
    return CheckResult(
        code="R6",
        pillar="R",
        severity="PASS",
        reason="Test pricing/deadline checks passed (or not applicable)",
    )


def _parse_ts_to_ms(mm: str, ss: str) -> int:
    return int(round((int(mm) * 60 + float(ss)) * 1000))


def _matches_segment_endpoint(display_ms: int, recorded_ms: int) -> bool:
    """The output guide permits fractional seconds and the rulebook uses tenths."""
    return display_ms == recorded_ms or display_ms == round(Fraction(recorded_ms, 100)) * 100


def check_r7_creative_recommendations(
    bundle: DatasetBundle,
    req: dict[str, str],
    parsed: dict[str, Any],
    approvals_by_key: dict[tuple[str, str, str], dict[str, str]] | None = None,
) -> CheckResult:
    """R7 [FAIL/FLAG]: Validate ad_variant_id, video segment bounds, copy quotes; FLAG image claims."""
    fails: list[str] = []
    flags: list[str] = []
    as_of = req["as_of"]
    case_id = req["case_id"]
    campaign_id = req["campaign_id"]

    # Pre-collect all visible video segments for this case's deliveries per ad_id
    case_scope_ids = {sc["scope_id"] for sc in bundle.scopes_by_case.get(case_id, [])}

    for idx, cr in enumerate(parsed["creative_recommendations_json"]):
        ad_id = cr.get("ad_variant_id")
        if ad_id is None:
            continue  # Brand-new creative brief

        ad = bundle.ads_by_id.get(ad_id)
        if ad is None or ad["campaign_id"] != campaign_id:
            fails.append(f"creative_recommendations[{idx}] invalid ad_variant_id {ad_id!r} for {campaign_id}")
            continue

        ref = (cr.get("reference") or "").strip()
        element = (cr.get("element") or "").strip().lower()
        media_path = (ad.get("media_path") or "").lower()

        if ref:
            m_ts = _TS_RANGE_RE.match(ref)
            if m_ts:
                start_ms = _parse_ts_to_ms(m_ts.group(1), m_ts.group(2))
                end_ms = _parse_ts_to_ms(m_ts.group(3), m_ts.group(4))
                # Find any visible video segment for this ad in this case's deliveries
                matching_segs: list[dict[str, Any]] = []
                for sid in case_scope_ids:
                    for d in bundle.deliveries_by_scope_ad.get((sid, ad_id), []):
                        if d["delivery_date"] <= as_of:
                            for seg in bundle.video_segments_by_delivery.get(d["delivery_id"], []):
                                if (
                                    seg["reported_on"] <= as_of
                                    and _matches_segment_endpoint(start_ms, seg["segment_start_ms"])
                                    and _matches_segment_endpoint(end_ms, seg["segment_end_ms"])
                                    and (not cr.get("source_id") or cr["source_id"] == seg["segment_report_id"])
                                ):
                                    matching_segs.append(seg)
                if not matching_segs:
                    fails.append(
                        f"creative_recommendations[{idx}] video reference {ref!r} ({start_ms}-{end_ms} ms) "
                        f"has no visible segment for {ad_id}"
                    )
            else:
                # Check quoted copy or copy/sentence/headline/CTA references
                copy_norm = _norm_text((ad.get("ad_copy") or "") + "\n" + (ad.get("cta") or ""))
                quotes = re.findall(r'[“"]([^"”]+)[”"]', ref)
                if quotes:
                    for q_str in quotes:
                        if _norm_text(q_str) not in copy_norm:
                            fails.append(
                                f"creative_recommendations[{idx}] quoted copy {q_str!r} not in {ad_id} ad_copy/cta"
                            )
                elif any(k in element for k in ("copy", "headline", "cta", "sentence", "text")):
                    if _norm_text(ref) not in copy_norm:
                        fails.append(
                            f"creative_recommendations[{idx}] copy reference {ref!r} not in {ad_id} ad_copy/cta"
                        )
                elif media_path.endswith((".jpg", ".jpeg", ".png", ".webp")) or any(
                    k in element or k in ref.lower()
                    for k in ("still", "image", "cup", "photo", "background", "scene")
                ):
                    vision_verified = approvals_by_key is not None and any(
                        cid == case_id
                        and aid == ad_id
                        and rec.get("decision") in {"approved", "approved_with_crop"}
                        and (rec.get("source_model") or "").strip()
                        for (cid, aid, _), rec in approvals_by_key.items()
                    )
                    if not vision_verified:
                        flags.append(
                            f"creative_recommendations[{idx}] image-detail claim ({ref!r}) unverified without LLM vision judge"
                        )

    if fails:
        return CheckResult(code="R7", pillar="R", severity="FAIL", reason="; ".join(fails[:3]))
    if flags:
        return CheckResult(code="R7", pillar="R", severity="FLAG", reason="; ".join(flags[:3]))
    return CheckResult(
        code="R7",
        pillar="R",
        severity="PASS",
        reason="All creative recommendations verified against ads and visible video segments",
    )
