"""Decision checks D1-D8 and ELIG-11."""

from __future__ import annotations

import re
from collections import defaultdict
from fractions import Fraction
from typing import Any

from .loader import DatasetBundle
from .models import CheckResult
from .switches import _CREATIVE_LIMIT, _CREATIVE_QUESTION, BundleOption, DetectedSwitches
from .visibility import (
    RecomputedCandidate,
    eval_fraction_operator,
    get_governing_ad_limit,
    get_visible_deliveries,
)

_CROP_RE = re.compile(r"\btop\s+(\d+)%\s+of\s+(?:(?:the|its)\s+)?(?:image|height)", re.I)
_LOCKED_RE = re.compile(r"must run in full|no alternate artwork,\s*crop|no crop|production is locked", re.I)


def _elig11_required_pairs(bundle: DatasetBundle, req: dict[str, str]) -> set[tuple[str, str]]:
    q, cid, as_of = req["question"], req["case_id"], req["as_of"]
    q_req = bool(re.search(_CREATIVE_QUESTION, q, re.I)) and not re.search(
        r"\buse the wording on the live ads and their current approval records\b", q, re.I
    )
    pairs: set[tuple[str, str]] = set()
    for sc in bundle.scopes_by_case.get(cid, []):
        if sc["eligible"] != 1:
            continue
        sid = sc["scope_id"]
        for aid in sorted({d["ad_id"] for d in bundle.deliveries_by_scope.get(sid, [])}):
            ad = bundle.ads_by_id.get(aid)
            if not ad or ad["ad_source"] != "campaign" or not get_visible_deliveries(bundle, sid, aid, as_of):
                continue
            if q_req:
                pairs.add((sid, aid))
                continue
            lim = get_governing_ad_limit(bundle, sid, aid, as_of)
            reason = (lim or {}).get("reason") or ""
            if re.search(_CREATIVE_LIMIT, reason, re.I) or re.search(r"creative names the other market", reason, re.I):
                pairs.add((sid, aid))
    return pairs


def _elig11_candidate_passes(
    bundle: DatasetBundle,
    req: dict[str, str],
    scope_id: str,
    ad_id: str,
    approvals_by_key: dict[tuple[str, str, str], dict[str, str]] | None,
    required_pairs: set[tuple[str, str]] | None = None,
) -> tuple[bool, str | None]:
    if approvals_by_key is None:
        return True, None
    req_pairs = required_pairs if required_pairs is not None else _elig11_required_pairs(bundle, req)
    rec = approvals_by_key.get((req["case_id"], ad_id, scope_id))
    is_req = (scope_id, ad_id) in req_pairs
    if not is_req:
        if rec is not None and rec["decision"] in {"not_approved", "unverified"}:
            return False, rec["decision"]
        return True, None
    if rec is None:
        return False, "missing"
    dec = rec["decision"]
    if dec == "not_required":
        return False, "not_required_for_required_placement"
    if dec in {"not_approved", "unverified"}:
        return False, dec
    if not (rec.get("observation") or "").strip():
        return False, "missing_observation"
    lim = get_governing_ad_limit(bundle, scope_id, ad_id, req["as_of"])
    req_text = req["question"] + "\n" + ((lim or {}).get("reason") or "")
    crop_vals = {int(m) for m in _CROP_RE.findall(req_text) if 0 < int(m) < 100}
    expected_crop = f"top {next(iter(crop_vals))}% of height" if len(crop_vals) == 1 and not _LOCKED_RE.search(req_text) else ""
    if dec == "approved_with_crop":
        if not expected_crop or rec.get("crop") != expected_crop:
            return False, "invalid_crop"
        return True, None
    if dec == "approved":
        if expected_crop and re.search(r"only cleared render|display only", req_text, re.I):
            return False, "missing_required_crop"
        return True, None
    return False, dec


def _scope_cap_or_inf(scope: dict[str, Any] | None) -> float:
    if scope is None or scope.get("max_spend_usd") is None:
        return float("inf")
    return float(scope["max_spend_usd"])


def check_d1_budget_reconciliation(
    req: dict[str, str], parsed: dict[str, Any]
) -> CheckResult:
    """D1 [FAIL]: sum(allocations) + unallocated = budget_usd (0.01); unalloc >= 0; alloc > 0."""
    budget = float(req["budget_usd"])
    unalloc = float(parsed["unallocated_budget_usd"])
    allocs = parsed["allocations_json"]

    bad_pos = [
        f"{a['ad_variant_id']}@{a['scope']['scope_id']}={a['allocation_usd']}"
        for a in allocs
        if float(a["allocation_usd"]) <= 0
    ]
    if bad_pos:
        return CheckResult(
            code="D1",
            pillar="D",
            severity="FAIL",
            reason=f"Non-positive allocation_usd: {', '.join(bad_pos[:3])}",
        )
    if unalloc < -1e-9:
        return CheckResult(
            code="D1",
            pillar="D",
            severity="FAIL",
            reason=f"Negative unallocated_budget_usd ({unalloc})",
        )
    total_alloc = sum(float(a["allocation_usd"]) for a in allocs)
    diff = abs((total_alloc + unalloc) - budget)
    if diff > 0.01 + 1e-9:
        return CheckResult(
            code="D1",
            pillar="D",
            severity="FAIL",
            reason=(
                f"Budget mismatch: sum(alloc)={total_alloc:.2f} + unalloc={unalloc:.2f} "
                f"!= budget={budget:.2f}"
            ),
        )
    return CheckResult(
        code="D1",
        pillar="D",
        severity="PASS",
        reason=f"Budget reconciles ({total_alloc:.2f} + {unalloc:.2f} = {budget:.2f})",
    )


def check_d2_eligibility(
    bundle: DatasetBundle, req: dict[str, str], parsed: dict[str, Any]
) -> CheckResult:
    """D2 [FAIL]: funded scope belongs to case with eligible=1; ad is campaign ad with visible delivery."""
    case_id = req["case_id"]
    campaign_id = req["campaign_id"]
    as_of = req["as_of"]
    errors: list[str] = []

    for a in parsed["allocations_json"]:
        ad_id = a["ad_variant_id"]
        scope_id = a["scope"]["scope_id"]
        scope = bundle.scopes_by_id.get(scope_id)
        if scope is None:
            errors.append(f"Unknown scope {scope_id}")
            continue
        if scope["case_id"] != case_id or scope["eligible"] != 1:
            errors.append(
                f"Ineligible scope {scope_id} (case_id={scope['case_id']}, eligible={scope['eligible']})"
            )
            continue
        ad = bundle.ads_by_id.get(ad_id)
        if ad is None or ad["ad_source"] != "campaign" or ad["campaign_id"] != campaign_id:
            errors.append(f"Invalid/non-campaign ad {ad_id} for {campaign_id}")
            continue
        deliveries = get_visible_deliveries(bundle, scope_id, ad_id, as_of)
        if not deliveries:
            errors.append(f"No visible delivery for ({scope_id}, {ad_id}) by {as_of}")

    if errors:
        return CheckResult(
            code="D2",
            pillar="D",
            severity="FAIL",
            reason="; ".join(errors[:3]),
        )
    return CheckResult(
        code="D2",
        pillar="D",
        severity="PASS",
        reason="All funded placements are eligible campaign ads with visible deliveries",
    )


def check_d3_scope_pool_caps(
    bundle: DatasetBundle, parsed: dict[str, Any]
) -> CheckResult:
    """D3 [FAIL]: per-scope total <= case_scopes.max_spend_usd (when non-null; NULL on eligible=1 means no scope cap)."""
    by_scope: dict[str, float] = defaultdict(float)
    for a in parsed["allocations_json"]:
        by_scope[a["scope"]["scope_id"]] += float(a["allocation_usd"])

    errors: list[str] = []
    for scope_id, total in by_scope.items():
        scope = bundle.scopes_by_id.get(scope_id)
        if scope is None or scope["eligible"] != 1:
            continue  # Handled by D2 eligibility
        cap = scope["max_spend_usd"]
        if cap is None:
            continue  # ELIG-04: eligible=1 with max_spend_usd IS NULL has no scope-level cap
        if float(cap) <= 0:
            errors.append(f"Scope {scope_id} has zero max_spend_usd ({cap})")
        elif total > float(cap) + 1e-6:
            errors.append(f"Scope {scope_id} total ${total:.2f} exceeds pool cap ${float(cap):.2f}")

    if errors:
        return CheckResult(
            code="D3",
            pillar="D",
            severity="FAIL",
            reason="; ".join(errors[:3]),
        )
    return CheckResult(
        code="D3",
        pillar="D",
        severity="PASS",
        reason="All per-scope totals are within shared scope pool caps",
    )


def check_d4_ad_limits(
    bundle: DatasetBundle, req: dict[str, str], parsed: dict[str, Any]
) -> CheckResult:
    """D4 [FAIL]: each funded (scope, ad) <= governing ad_limits.max_spend_usd; 0 limit means not funded."""
    as_of = req["as_of"]
    by_pair: dict[tuple[str, str], float] = defaultdict(float)
    for a in parsed["allocations_json"]:
        by_pair[(a["scope"]["scope_id"], a["ad_variant_id"])] += float(a["allocation_usd"])

    errors: list[str] = []
    for (scope_id, ad_id), total in by_pair.items():
        limit_row = get_governing_ad_limit(bundle, scope_id, ad_id, as_of)
        if limit_row is None:
            continue
        max_spend = limit_row["max_spend_usd"]
        rem_cap = limit_row["remaining_capacity"]
        if rem_cap is not None and int(rem_cap) == 0:
            errors.append(
                f"({scope_id}, {ad_id}) funded ${total:.2f} despite {limit_row['limit_id']} remaining_capacity=0"
            )
        elif max_spend is not None and float(max_spend) == 0.0:
            errors.append(
                f"({scope_id}, {ad_id}) funded ${total:.2f} despite {limit_row['limit_id']} $0 limit"
            )
        elif max_spend is not None and total > float(max_spend) + 1e-6:
            errors.append(
                f"({scope_id}, {ad_id}) funded ${total:.2f} > {limit_row['limit_id']} cap ${float(max_spend):.2f}"
            )

    if errors:
        return CheckResult(
            code="D4",
            pillar="D",
            severity="FAIL",
            reason="; ".join(errors[:3]),
        )
    return CheckResult(
        code="D4",
        pillar="D",
        severity="PASS",
        reason="All funded placements satisfy governing ad_limits",
    )


def _valid_bundle_subsets(
    bundle: DatasetBundle,
    req: dict[str, str],
    sw: DetectedSwitches,
) -> list[tuple[list[BundleOption], dict[tuple[str, str], float], int]]:
    """Enumerate valid non-overlapping ALLOC-08 bundle option subsets and their total outcomes."""
    options = sw.bundle_options
    if not options:
        return []
    budget = float(req["budget_usd"])
    as_of = req["as_of"]
    sec_op = req["secondary_operator"]
    sec_lim = float(req["secondary_limit_pct"])
    n_opts = len(options)
    valid: list[tuple[list[BundleOption], dict[tuple[str, str], float], int]] = []

    for mask in range(1, 1 << n_opts):
        chosen = [options[i] for i in range(n_opts) if mask & (1 << i)]
        # (a) No two selected options overlap
        labels = {o.label for o in chosen}
        if any(o.overlaps_with & labels for o in chosen):
            continue

        # Aggregate spend, outcomes, secondary counts per leg/scope/rollout
        alloc_map: dict[tuple[str, str], float] = defaultdict(float)
        scope_spend: dict[str, float] = defaultdict(float)
        tot_spend = 0.0
        tot_outcomes = 0
        tot_num = 0
        tot_den = 0
        has_all_sec = True
        per_market_sec: dict[str, list[int]] = defaultdict(lambda: [0, 0])

        for o in chosen:
            for leg in o.legs:
                if leg.scope_id in sw.excluded_scopes or leg.ad_id in sw.excluded_ads:
                    has_all_sec = False
                    break
                alloc_map[(leg.scope_id, leg.ad_id)] += leg.spend_usd
                scope_spend[leg.scope_id] += leg.spend_usd
                tot_spend += leg.spend_usd
                tot_outcomes += leg.projected_outcomes
                if leg.projected_sec_num is None or leg.projected_sec_den is None:
                    has_all_sec = False
                else:
                    tot_num += leg.projected_sec_num
                    tot_den += leg.projected_sec_den
                    per_market_sec[leg.scope_id][0] += leg.projected_sec_num
                    per_market_sec[leg.scope_id][1] += leg.projected_sec_den
            if not has_all_sec:
                break

        if not has_all_sec or tot_spend > budget + 1e-6:
            continue

        # Check scope & ad_limits caps
        caps_ok = True
        for sid, sp in scope_spend.items():
            sc = bundle.scopes_by_id.get(sid)
            if sc is None or sc["eligible"] != 1:
                caps_ok = False
                break
            sc_cap = sc["max_spend_usd"]
            if sc_cap is not None and (float(sc_cap) <= 0 or sp > float(sc_cap) + 1e-6):
                caps_ok = False
                break
        if not caps_ok:
            continue

        for (sid, aid), sp in alloc_map.items():
            lim = get_governing_ad_limit(bundle, sid, aid, as_of)
            if lim is not None:
                if lim["remaining_capacity"] is not None and int(lim["remaining_capacity"]) == 0:
                    caps_ok = False
                    break
                if lim["max_spend_usd"] is not None and (
                    float(lim["max_spend_usd"]) <= 0 or sp > float(lim["max_spend_usd"]) + 1e-6
                ):
                    caps_ok = False
                    break
        if not caps_ok:
            continue

        # Check combined rollout secondary cap + extra rollout / per-market caps (MET-04 / ELIG-10)
        if tot_den <= 0:
            continue
        rollout_frac = Fraction(100 * tot_num, tot_den)
        if not eval_fraction_operator(rollout_frac, sec_op, sec_lim):
            continue
        sec_ok = True
        for ex_op, ex_lim, ex_lvl, ex_hint in sw.extra_secondary_caps:
            if ex_hint is not None and ex_hint != req["secondary_metric"]:
                continue
            if ex_lvl == "rollout":
                if not eval_fraction_operator(rollout_frac, ex_op, ex_lim):
                    sec_ok = False
                    break
            elif ex_lvl == "per_market":
                for _, (m_num, m_den) in per_market_sec.items():
                    if m_den <= 0 or not eval_fraction_operator(
                        Fraction(100 * m_num, m_den), ex_op, ex_lim
                    ):
                        sec_ok = False
                        break
                if not sec_ok:
                    break
        if not sec_ok:
            continue

        valid.append((chosen, dict(alloc_map), tot_outcomes))

    return valid


def match_bundle_options(
    bundle: DatasetBundle, req: dict[str, str], parsed: dict[str, Any], sw: DetectedSwitches
) -> list[BundleOption]:
    """Find a valid signed subset matching the funded placement amounts."""
    allocations: dict[tuple[str, str], Fraction] = defaultdict(Fraction)
    for a in parsed["allocations_json"]:
        allocations[(a["scope"]["scope_id"], a["ad_variant_id"])] += Fraction(str(a["allocation_usd"]))
    for chosen, spend, _ in _valid_bundle_subsets(bundle, req, sw):
        if spend.keys() == allocations.keys() and all(
            round(Fraction(str(amount)), 2) == allocations[pair] for pair, amount in spend.items()
        ):
            return chosen
    return []


def _is_candidate_qualified(
    bundle: DatasetBundle,
    req: dict[str, str],
    cand: RecomputedCandidate,
    block_mode: bool = False,
    sw: DetectedSwitches | None = None,
    approvals_by_key: dict[tuple[str, str, str], dict[str, str]] | None = None,
    required_pairs: set[tuple[str, str]] | None = None,
) -> bool:
    scope = bundle.scopes_by_id.get(cand.scope_id)
    if scope is None or scope["case_id"] != req["case_id"] or scope["eligible"] != 1:
        return False
    if sw and sw.creative_approval_required and approvals_by_key is not None:
        ok_elig11, _ = _elig11_candidate_passes(
            bundle, req, cand.scope_id, cand.ad_id, approvals_by_key, required_pairs
        )
        if not ok_elig11:
            return False
    # ELIG-04: max_spend_usd IS NULL means no scope cap; 0.0 means $0 cap
    if scope["max_spend_usd"] is not None and float(scope["max_spend_usd"]) <= 0:
        return False
    if cand.remaining_capacity is not None and cand.remaining_capacity == 0:
        return False
    if cand.governing_limit_usd is not None and cand.governing_limit_usd <= 0:
        return False
    if len(cand.visible_delivery_ids) > 1 and not cand.pooling_allowed:
        return False
    if sw is not None:
        if cand.scope_id in sw.excluded_scopes or cand.ad_id in sw.excluded_ads:
            return False
        if sw.min_confirmed_outcomes is not None:
            if (
                cand.primary_status != "confirmed"
                or cand.qualifying_outcomes is None
                or cand.qualifying_outcomes < sw.min_confirmed_outcomes
            ):
                return False
    valid_pri_statuses = {"confirmed", "projected"} if block_mode else {"confirmed"}
    if cand.primary_status not in valid_pri_statuses:
        return False
    if cand.secondary_status != "confirmed" or cand.meets_limit is not True:
        return False
    for ex in cand.extra_secondary_results:
        if ex["status"] != "confirmed" or ex["meets_limit"] is not True:
            return False
    if req["objective"] == "net_value":
        eff_val = (
            cand.projected_primary_value
            if block_mode and cand.projected_primary_value is not None
            else cand.primary_value
        )
        if eff_val is None or eff_val <= 0:
            return False
    return True


def check_d6_funded_metric_qualification(
    bundle: DatasetBundle,
    req: dict[str, str],
    parsed: dict[str, Any],
    candidates: dict[tuple[str, str], RecomputedCandidate],
    block_mode: bool = False,
    sw: DetectedSwitches | None = None,
) -> CheckResult:
    """D6 [FAIL]: Funded placement has confirmed primary (or projected in block mode), all passing secondaries, and >0 net_value."""
    from .visibility import recompute_candidate

    if sw and sw.bundle_mode and sw.bundle_options and parsed["allocations_json"]:
        if not match_bundle_options(bundle, req, parsed, sw):
            return CheckResult("D6", "D", "FAIL", "Funded bundle fails the signed projected rollout constraints")
        return CheckResult("D6", "D", "PASS", "Funded bundle meets the signed projected rollout constraints")

    errors: list[str] = []
    valid_pri_statuses = {"confirmed", "projected"} if block_mode else {"confirmed"}

    for a in parsed["allocations_json"]:
        scope_id = a["scope"]["scope_id"]
        ad_id = a["ad_variant_id"]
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
            errors.append(f"({scope_id}, {ad_id}) has no visible delivery/metrics")
            continue
        if len(cand.visible_delivery_ids) > 1 and not cand.pooling_allowed:
            errors.append(f"({scope_id}, {ad_id}) disallowed pooling: {cand.pooling_reason}")
        if cand.primary_status not in valid_pri_statuses:
            errors.append(
                f"({scope_id}, {ad_id}) primary status {cand.primary_status!r} not in {sorted(valid_pri_statuses)}"
            )
        if cand.secondary_status != "confirmed" or cand.meets_limit is not True:
            errors.append(
                f"({scope_id}, {ad_id}) secondary not confirmed/passing "
                f"(status={cand.secondary_status!r}, meets_limit={cand.meets_limit})"
            )
        for ex in cand.extra_secondary_results:
            if ex["status"] != "confirmed" or ex["meets_limit"] is not True:
                errors.append(
                    f"({scope_id}, {ad_id}) extra secondary {ex['metric']} not confirmed/passing "
                    f"(status={ex['status']!r}, meets_limit={ex['meets_limit']})"
                )
        if req["objective"] == "net_value":
            eff_val = (
                cand.projected_primary_value
                if block_mode and cand.projected_primary_value is not None
                else cand.primary_value
            )
            if eff_val is None or eff_val <= 0:
                errors.append(
                    f"({scope_id}, {ad_id}) net_value={eff_val} is not positive"
                )

    if errors:
        return CheckResult(
            code="D6",
            pillar="D",
            severity="FAIL",
            reason="; ".join(errors[:3]),
        )
    return CheckResult(
        code="D6",
        pillar="D",
        severity="PASS",
        reason="All funded placements have confirmed passing metrics",
    )


def check_d8_empty_allocation_validity(
    bundle: DatasetBundle,
    req: dict[str, str],
    parsed: dict[str, Any],
    candidates: dict[tuple[str, str], RecomputedCandidate],
    block_mode: bool = False,
    abstention_triggered: bool = False,
    sw: DetectedSwitches | None = None,
    approvals_by_key: dict[tuple[str, str, str], dict[str, str]] | None = None,
) -> CheckResult:
    """D8 [FAIL]: allocations_json = [] only if budget=0, no candidate qualifies, block/bundle invalid, or ABST-01."""
    if parsed["allocations_json"]:
        return CheckResult(
            code="D8",
            pillar="D",
            severity="PASS",
            reason="Non-empty allocations",
        )

    budget = float(req["budget_usd"])
    if budget <= 0:
        return CheckResult(
            code="D8",
            pillar="D",
            severity="PASS",
            reason="Empty allocation valid because budget_usd = 0",
        )
    if abstention_triggered:
        return CheckResult(
            code="D8",
            pillar="D",
            severity="PASS",
            reason="Empty allocation valid under ABST-01 abstention",
        )

    # Simplified ABST-01: unresolvable switch cue affecting decision and documented in rationale/refs
    if sw is not None and sw.uncertain_cues and parsed.get("rationale", "").strip():
        return CheckResult(
            code="D8",
            pillar="D",
            severity="PASS",
            reason="Empty allocation valid under simplified ABST-01 unresolved-cue abstention",
        )

    if sw is not None and sw.bundle_mode and sw.bundle_options:
        valid_subsets = _valid_bundle_subsets(bundle, req, sw)
        if not valid_subsets:
            return CheckResult(
                code="D8",
                pillar="D",
                severity="PASS",
                reason="Empty allocation valid because zero bundle subsets qualify",
            )

    req_pairs = _elig11_required_pairs(bundle, req) if (sw and sw.creative_approval_required and approvals_by_key is not None) else None
    qualified = [
        c
        for c in candidates.values()
        if _is_candidate_qualified(
            bundle, req, c, block_mode=block_mode, sw=sw,
            approvals_by_key=approvals_by_key, required_pairs=req_pairs,
        )
    ]
    if block_mode:
        qualified = [
            c
            for c in qualified
            if (
                (b_price := (c.block_price_usd if c.block_price_usd is not None else budget))
                <= min(budget, _scope_cap_or_inf(bundle.scopes_by_id.get(c.scope_id))) + 1e-6
            )
        ]

    if not qualified:
        return CheckResult(
            code="D8",
            pillar="D",
            severity="PASS",
            reason="Empty allocation valid because zero candidates qualify",
        )

    return CheckResult(
        code="D8",
        pillar="D",
        severity="FAIL",
        reason=(
            f"allocations_json is empty despite budget=${budget:.2f} and "
            f"{len(qualified)} qualified candidate(s)"
        ),
    )


def check_d5_question_constraints(
    bundle: DatasetBundle,
    req: dict[str, str],
    parsed: dict[str, Any],
    candidates: dict[tuple[str, str], RecomputedCandidate],
    sw: DetectedSwitches,
) -> CheckResult:
    """D5 [FAIL when detected, FLAG when uncertain]: Question-stated constraints."""
    errors: list[str] = []
    flags: list[str] = list(sw.uncertain_cues)
    allocs = parsed["allocations_json"]
    budget = float(req["budget_usd"])

    for a in allocs:
        sid = a["scope"]["scope_id"]
        aid = a["ad_variant_id"]
        amt = float(a["allocation_usd"])
        cand = candidates.get((sid, aid))

        if sid in sw.excluded_scopes:
            errors.append(f"Funded question-excluded scope {sid}")
        if aid in sw.excluded_ads:
            errors.append(f"Funded question-excluded ad {aid}")
        if sw.min_confirmed_outcomes is not None and cand is not None:
            if (
                cand.primary_status != "confirmed"
                or cand.qualifying_outcomes is None
                or cand.qualifying_outcomes < sw.min_confirmed_outcomes
            ):
                errors.append(
                    f"({sid}, {aid}) outcomes={cand.qualifying_outcomes} (status={cand.primary_status}) < min {sw.min_confirmed_outcomes}"
                )
        if cand is not None and not sw.bundle_mode:
            for ex in cand.extra_secondary_results:
                if ex["status"] != "confirmed" or ex["meets_limit"] is not True:
                    errors.append(
                        f"({sid}, {aid}) fails {ex['scope_level']} extra secondary {ex['metric']} "
                        f"(status={ex['status']}, val={ex['value']}, {ex['operator']} {ex['limit_pct']}%)"
                    )

        if sw.block_mode and cand is not None:
            exp_price = cand.block_price_usd
            if exp_price is not None:
                if abs(amt - exp_price) > 0.01:
                    errors.append(
                        f"Block mode partial/mismatched spend ${amt:.2f} != block price ${exp_price:.2f}"
                    )
                sc_cap = _scope_cap_or_inf(bundle.scopes_by_id.get(sid))
                if exp_price > min(budget, sc_cap) + 1e-6:
                    errors.append(
                        f"Block price ${exp_price:.2f} exceeds min(budget=${budget:.2f}, scope_cap=${sc_cap:.2f})"
                    )
            if cand.block_price_disagreement:
                flags.append(cand.block_price_disagreement)

    if sw.block_mode and len(allocs) > 1:
        errors.append(f"Block mode allows at most 1 block, got {len(allocs)}")

    for ad_set, cap in sw.shared_ad_group_caps:
        grp_sum = sum(float(a["allocation_usd"]) for a in allocs if a["ad_variant_id"] in ad_set)
        if grp_sum > cap + 1e-6:
            errors.append(f"Shared ad-group {sorted(ad_set)} spend ${grp_sum:.2f} > cap ${cap:.2f}")

    if sw.bundle_mode and sw.bundle_options and allocs:
        alloc_map: dict[tuple[str, str], float] = defaultdict(float)
        for a in allocs:
            alloc_map[(a["scope"]["scope_id"], a["ad_variant_id"])] += float(a["allocation_usd"])
        valid_subsets = _valid_bundle_subsets(bundle, req, sw)
        matched = any(
            set(sub_map.keys()) == set(alloc_map.keys())
            and all(abs(sub_map[k] - alloc_map[k]) <= 0.01 for k in sub_map)
            for _, sub_map, _ in valid_subsets
        )
        if not matched:
            errors.append("Allocation does not match any valid non-overlapping ALLOC-08 bundle subset")

    if errors:
        return CheckResult(code="D5", pillar="D", severity="FAIL", reason="; ".join(errors[:3]))
    if flags:
        return CheckResult(code="D5", pillar="D", severity="FLAG", reason="; ".join(flags[:3]))
    return CheckResult(
        code="D5",
        pillar="D",
        severity="PASS",
        reason="No question-stated constraints violated",
    )


def check_elig11_creative_approval(
    sw: DetectedSwitches,
    *,
    bundle: DatasetBundle | None = None,
    req: dict[str, str] | None = None,
    parsed: dict[str, Any] | None = None,
    approvals_by_key: dict[tuple[str, str, str], dict[str, str]] | None = None,
) -> CheckResult:
    """ELIG-11: Verify funded placements and required reviews when approvals are provided; otherwise FLAG."""
    if not sw.creative_approval_required:
        return CheckResult(
            code="ELIG-11",
            pillar="D",
            severity="PASS",
            reason="No placement-creative approval requirement detected",
        )
    if approvals_by_key is None or bundle is None or req is None or parsed is None:
        return CheckResult(
            code="ELIG-11",
            pillar="D",
            severity="FLAG",
            reason="creative approval unverified",
        )
    req_pairs = _elig11_required_pairs(bundle, req)
    funded_errors: list[str] = []
    for a in parsed["allocations_json"]:
        sid, aid = a["scope"]["scope_id"], a["ad_variant_id"]
        ok, status = _elig11_candidate_passes(bundle, req, sid, aid, approvals_by_key, req_pairs)
        if not ok:
            funded_errors.append(f"Funded ({sid}, {aid}) failed ELIG-11 ({status})")
    if funded_errors:
        return CheckResult(
            code="ELIG-11",
            pillar="D",
            severity="FAIL",
            reason="; ".join(funded_errors[:3]),
        )
    unverified_unfunded: list[str] = []
    for sid, aid in sorted(req_pairs):
        ok, status = _elig11_candidate_passes(bundle, req, sid, aid, approvals_by_key, req_pairs)
        if not ok and status in {"missing", "unverified", "not_required_for_required_placement"}:
            unverified_unfunded.append(f"({sid}, {aid})={status}")
    if unverified_unfunded:
        return CheckResult(
            code="ELIG-11",
            pillar="D",
            severity="FLAG",
            reason=f"ELIG-11 unverified/missing for unfunded required placement(s): {', '.join(unverified_unfunded[:3])}",
        )
    return CheckResult(
        code="ELIG-11",
        pillar="D",
        severity="PASS",
        reason=f"ELIG-11 approvals verified across {len(req_pairs)} required placement(s)",
    )


def _solve_lp_max(
    c: list[float],
    A_ub: list[list[float]],
    b_ub: list[float],
    bounds: list[tuple[float, float]],
) -> float:
    """Solve max c^T x s.t. A_ub x <= b_ub, lb <= x <= ub using scipy LP or pure-Python simplex fallback."""
    n = len(c)
    if n == 0:
        return 0.0
    try:
        from scipy.optimize import linprog  # type: ignore

        res = linprog([-v for v in c], A_ub=A_ub, b_ub=b_ub, bounds=bounds, method="highs")
        if res.success:
            return float(-res.fun)
    except Exception:
        pass

    # Pure-Python tableau simplex fallback (all constraints <= with RHS >= 0 and upper bounds).
    # Convert upper bounds x_i <= ub_i into explicit rows in A_ub.
    rows = [list(r) for r in A_ub]
    rhs = list(b_ub)
    for i, (lb, ub) in enumerate(bounds):
        assert lb == 0.0
        row = [0.0] * n
        row[i] = 1.0
        rows.append(row)
        rhs.append(ub)

    m = len(rows)
    # Build simplex tableau: m constraint rows + 1 objective row, width = n + m + 1
    tableau: list[list[float]] = []
    for i in range(m):
        slack = [0.0] * m
        slack[i] = 1.0
        tableau.append(rows[i] + slack + [rhs[i]])
    obj_row = [-v for v in c] + [0.0] * m + [0.0]
    tableau.append(obj_row)
    basis = [n + i for i in range(m)]

    for _ in range(500):
        # Bland's rule: first negative coefficient in objective row
        enter = -1
        for j in range(n + m):
            if tableau[-1][j] < -1e-11:
                enter = j
                break
        if enter == -1:
            break
        leave = -1
        best_ratio = float("inf")
        for i in range(m):
            a_ij = tableau[i][enter]
            if a_ij > 1e-11:
                ratio = tableau[i][-1] / a_ij
                if ratio < best_ratio - 1e-12 or (
                    abs(ratio - best_ratio) <= 1e-12 and basis[i] < basis[leave]
                ):
                    best_ratio = ratio
                    leave = i
        if leave == -1:
            break
        piv = tableau[leave][enter]
        tableau[leave] = [v / piv for v in tableau[leave]]
        for i in range(m + 1):
            if i == leave:
                continue
            factor = tableau[i][enter]
            if abs(factor) > 1e-15:
                tableau[i] = [
                    tableau[i][j] - factor * tableau[leave][j] for j in range(n + m + 1)
                ]
        basis[leave] = enter

    return float(tableau[-1][-1])


def _tie_sort_key(cand: RecomputedCandidate, sec_op: str) -> tuple[Any, ...]:
    sec_pct = cand.secondary_raw_pct if cand.secondary_raw_pct is not None else 0.0
    margin_key = sec_pct if sec_op == "<=" else -sec_pct
    outcomes = cand.qualifying_outcomes if cand.qualifying_outcomes is not None else 0
    return (margin_key, -outcomes, -cand.spend_usd, cand.scope_id, cand.ad_id)


def check_d7_optimality_and_ties(
    bundle: DatasetBundle,
    req: dict[str, str],
    parsed: dict[str, Any],
    candidates: dict[tuple[str, str], RecomputedCandidate],
    sw: DetectedSwitches,
    approvals_by_key: dict[tuple[str, str, str], dict[str, str]] | None = None,
) -> CheckResult:
    """D7 [FAIL]: Verify LP/enumeration optimality and ALLOC-03 tie order separately."""
    budget = float(req["budget_usd"])
    allocs = parsed["allocations_json"]
    alloc_map: dict[tuple[str, str], float] = defaultdict(float)
    for a in allocs:
        alloc_map[(a["scope"]["scope_id"], a["ad_variant_id"])] += float(a["allocation_usd"])

    # Qualified candidates respecting D5 exclusions/min_outcomes/extra_sec_cap/MET-04/ELIG-04/ELIG-11
    req_pairs = _elig11_required_pairs(bundle, req) if (sw.creative_approval_required and approvals_by_key is not None) else None
    qualified: list[RecomputedCandidate] = []
    for cand in candidates.values():
        if not _is_candidate_qualified(
            bundle, req, cand, block_mode=sw.block_mode, sw=sw,
            approvals_by_key=approvals_by_key, required_pairs=req_pairs,
        ):
            continue
        if sw.block_mode:
            qualified.append(cand)
        elif cand.per_dollar_score is not None and cand.per_dollar_score > 0:
            qualified.append(cand)

    if sw.bundle_mode and sw.bundle_options:
        valid_subsets = _valid_bundle_subsets(bundle, req, sw)
        best_outcomes = max((tot_o for _, _, tot_o in valid_subsets), default=0)
        plan_outcomes = 0
        for _, sub_map, tot_o in valid_subsets:
            if set(sub_map.keys()) == set(alloc_map.keys()) and all(
                abs(sub_map[k] - alloc_map[k]) <= 0.01 for k in sub_map
            ):
                plan_outcomes = tot_o
                break
        if best_outcomes > plan_outcomes:
            return CheckResult(
                code="D7",
                pillar="D",
                severity="FAIL",
                reason=f"Bundle plan outcomes {plan_outcomes} < optimal bundle {best_outcomes}",
            )
        return CheckResult(
            code="D7",
            pillar="D",
            severity="PASS",
            reason=f"Bundle selection matches exact enumeration optimum ({plan_outcomes} outcomes)",
        )

    if sw.block_mode:
        # Exact enumeration over single eligible blocks (ALLOC-07 / EXT-03)
        def _block_score(c: RecomputedCandidate) -> float:
            if req["objective"] == "net_value":
                if c.projected_primary_value is not None:
                    return c.projected_primary_value
                return c.primary_value or 0.0
            if c.projected_outcomes is not None:
                return float(c.projected_outcomes)
            return float(c.qualifying_outcomes or 0)

        best_val = 0.0
        for c in qualified:
            b_price = c.block_price_usd
            if b_price is None:
                continue
            s_cap = _scope_cap_or_inf(bundle.scopes_by_id.get(c.scope_id))
            if b_price <= min(budget, s_cap) + 1e-6:
                val = _block_score(c)
                if val > best_val:
                    best_val = val
        plan_val = 0.0
        for (sid, aid), amt in alloc_map.items():
            c = candidates.get((sid, aid))
            if c is not None:
                plan_val += _block_score(c)
        if best_val > plan_val + 1e-4:
            return CheckResult(
                code="D7",
                pillar="D",
                severity="FAIL",
                reason=f"Block plan value {plan_val:.2f} < optimal block {best_val:.2f}",
            )
        return CheckResult(
            code="D7",
            pillar="D",
            severity="PASS",
            reason="Block selection matches exact enumeration optimum",
        )

    if not qualified or budget <= 0:
        return CheckResult(
            code="D7",
            pillar="D",
            severity="PASS",
            reason="No qualified divisible candidates or zero budget",
        )

    # Divisible LP verification
    c_vec = [float(c.per_dollar_score or 0.0) for c in qualified]
    n = len(qualified)
    A_ub: list[list[float]] = []
    b_ub: list[float] = []

    # Total budget constraint
    A_ub.append([1.0] * n)
    b_ub.append(budget)

    # Scope pool constraints (ELIG-04: omit constraint when max_spend_usd IS NULL)
    scope_indices: dict[str, list[int]] = defaultdict(list)
    for idx, c in enumerate(qualified):
        scope_indices[c.scope_id].append(idx)
    for sid, idxs in scope_indices.items():
        sc_cap = bundle.scopes_by_id[sid]["max_spend_usd"]
        if sc_cap is None:
            continue
        row = [0.0] * n
        for i in idxs:
            row[i] = 1.0
        A_ub.append(row)
        b_ub.append(float(sc_cap))

    # Shared ad-group cap constraints
    for ad_set, cap in sw.shared_ad_group_caps:
        row = [1.0 if c.ad_id in ad_set else 0.0 for c in qualified]
        if any(row):
            A_ub.append(row)
            b_ub.append(cap)

    bounds: list[tuple[float, float]] = []
    for c in qualified:
        ub = c.governing_limit_usd if c.governing_limit_usd is not None else budget
        bounds.append((0.0, min(budget, float(ub))))

    opt_obj = _solve_lp_max(c_vec, A_ub, b_ub, bounds)
    plan_obj = sum(
        (c.per_dollar_score or 0.0) * alloc_map.get((c.scope_id, c.ad_id), 0.0)
        for c in qualified
    )
    tol = max(0.01, 1e-4 * abs(opt_obj))
    if opt_obj - plan_obj > tol:
        return CheckResult(
            code="D7",
            pillar="D",
            severity="FAIL",
            reason=f"Suboptimal allocation: plan objective {plan_obj:.4f} < LP optimum {opt_obj:.4f}",
        )

    # Check no qualified candidate left unfunded while budget & all caps remain
    rem_budget = budget - sum(alloc_map.values())
    if rem_budget > 0.01:
        scope_used: dict[str, float] = defaultdict(float)
        for (sid, _), amt in alloc_map.items():
            scope_used[sid] += amt
        for c in qualified:
            s_cap = _scope_cap_or_inf(bundle.scopes_by_id.get(c.scope_id))
            rem_scope = (s_cap - scope_used[c.scope_id]) if s_cap < float("inf") else rem_budget
            rem_ad = (
                (c.governing_limit_usd - alloc_map[(c.scope_id, c.ad_id)])
                if c.governing_limit_usd is not None
                else rem_budget
            )
            rem_grp = min(
                [
                    cap - sum(amt for (_, aid), amt in alloc_map.items() if aid in ad_set)
                    for ad_set, cap in sw.shared_ad_group_caps
                    if c.ad_id in ad_set
                ]
                or [rem_budget]
            )
            if min(rem_budget, rem_scope, rem_ad, rem_grp) > 0.01:
                return CheckResult(
                    code="D7",
                    pillar="D",
                    severity="FAIL",
                    reason=(
                        f"Qualified ({c.scope_id}, {c.ad_id}) left unfunded despite "
                        f"remaining budget=${rem_budget:.2f} and cap room"
                    ),
                )

    # Separate ALLOC-03 tie-order verification on equal-score candidates
    sec_op = req["secondary_operator"]
    for i in range(n):
        for j in range(i + 1, n):
            ci, cj = qualified[i], qualified[j]
            if abs((ci.per_dollar_score or 0.0) - (cj.per_dollar_score or 0.0)) > 1e-9:
                continue
            if _tie_sort_key(cj, sec_op) < _tie_sort_key(ci, sec_op):
                winner, loser = cj, ci
            else:
                winner, loser = ci, cj
            loser_amt = alloc_map.get((loser.scope_id, loser.ad_id), 0.0)
            if loser_amt <= 0.01:
                continue
            scope_used_w = sum(
                amt for (sid, _), amt in alloc_map.items() if sid == winner.scope_id
            )
            w_cap = _scope_cap_or_inf(bundle.scopes_by_id.get(winner.scope_id))
            rem_scope_w = (w_cap - scope_used_w) if w_cap < float("inf") else budget
            rem_ad_w = (
                (winner.governing_limit_usd - alloc_map.get((winner.scope_id, winner.ad_id), 0.0))
                if winner.governing_limit_usd is not None
                else budget
            )
            if min(rem_scope_w, rem_ad_w) > 0.01:
                return CheckResult(
                    code="D7",
                    pillar="D",
                    severity="FAIL",
                    reason=(
                        f"ALLOC-03 tie violation: ({loser.scope_id}, {loser.ad_id}) funded "
                        f"while higher-priority tied ({winner.scope_id}, {winner.ad_id}) had room"
                    ),
                )

    return CheckResult(
        code="D7",
        pillar="D",
        severity="PASS",
        reason=f"Matches LP optimum ({plan_obj:.4f} == {opt_obj:.4f}) and ALLOC-03 tie rules",
    )

