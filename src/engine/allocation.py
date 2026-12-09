"""Stage 5: Candidate gating, ranking, tie-breaking, greedy allocation, abstention (ALLOC-01..06, ABST-01)."""

from __future__ import annotations

from fractions import Fraction
from typing import Any, Optional


def alloc_01_qualifies(
    candidate: dict[str, Any],
    objective: str,
    switch_bundle: Optional[dict[str, Any]] = None,
) -> tuple[bool, Optional[str]]:
    """ALLOC-01: Check all Phase 1 + Phase 2a funding preconditions and return (qualifies, fail_reason)."""
    if candidate.get("question_excluded"):
        return False, "question_excluded"

    if candidate.get("elig11_block_reason"):
        return False, candidate["elig11_block_reason"]

    if candidate["scope_cap_usd"] is not None and candidate["scope_cap_usd"] <= 0:
        return False, "scope_cap_zero"

    ad_cap = candidate["ad_cap_usd"]
    if ad_cap is not None and ad_cap <= 0:
        return False, "ad_limit_zero"

    if not candidate["pool_safe"] and candidate["pool_note"] != "all_batches_pending_review":
        return False, f"unpoolable_deliveries:{candidate['pool_note']}"

    block_on = bool(switch_bundle and switch_bundle.get("block_mode", {}).get("enabled"))
    p_status = candidate["primary"]["status"]
    if p_status != "confirmed" and not (block_on and p_status == "projected"):
        return False, f"primary_{p_status}"

    if candidate["spend_usd"] <= 0:
        return False, "zero_historical_spend"

    if objective == "net_value":
        p_val = candidate["primary"]["raw_value"]
        if p_val is None or p_val <= 0:
            return False, "non_positive_net_value"

    if switch_bundle and switch_bundle.get("min_confirmed_outcomes", {}).get("enabled"):
        min_k = switch_bundle["min_confirmed_outcomes"]["min_outcomes"]
        outcomes = candidate.get("qualifying_outcomes")
        if min_k is not None and (outcomes is None or outcomes < min_k):
            return False, f"below_min_confirmed_outcomes_{min_k}"

    s_status = candidate["secondary"]["status"]
    if s_status != "confirmed":
        return False, f"secondary_{s_status}"

    if candidate["secondary"]["meets_limit"] is not True:
        return False, "failed_secondary_limit"

    for ex in candidate.get("extra_secondaries", []):
        if ex["status"] != "confirmed":
            return False, f"extra_secondary_{ex['name']}_{ex['status']}"
        if ex["meets_limit"] is not True:
            return False, f"failed_extra_secondary_{ex['name']}"

    return True, None


def alloc_02_score(candidate: dict[str, Any], objective: str) -> Fraction:
    """ALLOC-02: Compute exact per-dollar marginal return score (higher is better)."""
    spend = candidate["spend_usd"]
    outcomes = candidate["qualifying_outcomes"]
    if objective in ("cost_per_outcome", "max_confirmed_outcomes"):
        return Fraction(outcomes) / spend
    if objective == "net_value":
        return candidate["primary"]["raw_value"] / spend
    raise ValueError(f"Unsupported objective: {objective}")


def alloc_03_sort_key(
    candidate: dict[str, Any],
    objective: str,
    secondary_operator: str,
) -> tuple[Any, ...]:
    """ALLOC-03: Deterministic exact sort key implementing ranking and 4-step tie-break."""
    primary_score = alloc_02_score(candidate, objective)
    sec_raw = candidate["secondary"]["raw_value"]
    sec_margin_key = sec_raw if secondary_operator == "<=" else -sec_raw
    outcomes = candidate["qualifying_outcomes"]
    spend = candidate["spend_usd"]
    return (
        -primary_score,
        sec_margin_key,
        -outcomes,
        -spend,
        candidate["scope_id"],
        candidate["ad_variant_id"],
    )


def abst_01_check_abstention(
    evaluated_candidates: list[dict[str, Any]],
    ambiguities: list[str],
    switch_bundle: Optional[dict[str, Any]] = None,
) -> tuple[bool, Optional[str]]:
    """ABST-01: Abstain when unknown template affects block-mode choice or winner is indeterminate."""
    _ = evaluated_candidates, ambiguities
    if switch_bundle and switch_bundle.get("unknown_templates"):
        if switch_bundle.get("block_mode", {}).get("enabled"):
            return True, "unknown_template_in_block_mode"
    return False, None


def alloc_05_unallocated(budget_usd: Fraction, allocations: list[dict[str, Any]]) -> Fraction:
    """ALLOC-05: Compute exact remaining unallocated budget."""
    spent = sum((a["allocation_usd"] for a in allocations), Fraction(0))
    return budget_usd - spent


def alloc_06_empty_allocation(budget_usd: Fraction) -> tuple[list[dict[str, Any]], Fraction]:
    """ALLOC-06: Emit empty allocations and full budget as unallocated."""
    return [], budget_usd


def alloc_07_select_block(
    evaluated_candidates: list[dict[str, Any]],
    request_ctx: dict[str, Any],
    ambiguities: list[str],
    switch_bundle: dict[str, Any],
) -> tuple[list[dict[str, Any]], Fraction, list[dict[str, Any]]]:
    """ALLOC-07: Indivisible block selection (single winning block at full block price)."""
    budget_usd: Fraction = request_ctx["budget_usd"]
    objective: str = request_ctx["objective"]
    operator: str = request_ctx["secondary_operator"]

    abstain, abstain_reason = abst_01_check_abstention(evaluated_candidates, ambiguities, switch_bundle)

    passing: list[dict[str, Any]] = []
    annotated: list[dict[str, Any]] = []
    for cand in evaluated_candidates:
        ok, fail_reason = alloc_01_qualifies(cand, objective, switch_bundle)
        block_price = cand.get("block_price_usd")
        if block_price is None:
            block_price = cand["ad_cap_usd"] if cand.get("ad_cap_usd") is not None else budget_usd
        if ok and (
            block_price <= 0
            or block_price > budget_usd
            or (cand["scope_cap_usd"] is not None and block_price > cand["scope_cap_usd"])
        ):
            ok = False
            fail_reason = "block_exceeds_budget_or_scope_cap"
        item = {
            **cand,
            "qualified": ok,
            "per_dollar_score": alloc_02_score(cand, objective) if ok else None,
            "allocated_usd": Fraction(0),
            "unfunded_reason": fail_reason,
        }
        annotated.append(item)
        if ok:
            passing.append(item)

    if abstain:
        for item in passing:
            item["unfunded_reason"] = f"abstention:{abstain_reason}"
        allocs, unalloc = alloc_06_empty_allocation(budget_usd)
        return allocs, unalloc, annotated

    if budget_usd <= 0 or not passing:
        for item in passing:
            item["unfunded_reason"] = "zero_budget"
        allocs, unalloc = alloc_06_empty_allocation(budget_usd)
        return allocs, unalloc, annotated

    def _block_sort_key(c: dict[str, Any]) -> tuple[Any, ...]:
        total_val = c["primary"]["raw_value"]
        sec_raw = c["secondary"]["raw_value"]
        sec_margin = sec_raw if operator == "<=" else -sec_raw
        hist_o = c.get("historical_outcomes") if c.get("historical_outcomes") is not None else (c.get("qualifying_outcomes") or 0)
        hist_s = c.get("historical_spend_usd") if c.get("historical_spend_usd") is not None else c["spend_usd"]
        return (-total_val, sec_margin, -hist_o, -hist_s, c["scope_id"], c["ad_variant_id"])

    passing.sort(key=_block_sort_key)
    winner = passing[0]
    b_price = winner.get("block_price_usd")
    if b_price is None:
        b_price = winner["ad_cap_usd"] if winner.get("ad_cap_usd") is not None else budget_usd
    winner["allocated_usd"] = b_price
    winner["unfunded_reason"] = None
    for loser in passing[1:]:
        loser["unfunded_reason"] = "block_mode_single_winner_selected"

    allocations = [
        {
            "ad_variant_id": winner["ad_variant_id"],
            "scope": {"scope_id": winner["scope_id"]},
            "allocation_usd": b_price,
        }
    ]
    unallocated = alloc_05_unallocated(budget_usd, allocations)
    return allocations, unallocated, annotated


def alloc_08_select_bundle(
    evaluated_candidates: list[dict[str, Any]],
    request_ctx: dict[str, Any],
    ambiguities: list[str],
    switch_bundle: dict[str, Any],
) -> tuple[list[dict[str, Any]], Fraction, list[dict[str, Any]]]:
    """ALLOC-08: Enumerate valid non-overlapping discrete booking subsets and pick best."""
    budget_usd: Fraction = request_ctx["budget_usd"]
    sec_op: str = request_ctx["secondary_operator"]
    sec_limit: Fraction = request_ctx["secondary_limit_pct"]
    options: list[dict[str, Any]] = switch_bundle.get("bundle_mode", {}).get("options", [])

    abstain, abstain_reason = abst_01_check_abstention(evaluated_candidates, ambiguities, switch_bundle)

    cand_by_sa = {(c["scope_id"], c["ad_variant_id"]): c for c in evaluated_candidates}
    scope_id_by_region: dict[str, str] = {}
    scope_cap_by_id: dict[str, Optional[Fraction]] = {}
    for c in evaluated_candidates:
        reg = (c.get("scope_row", {}).get("region") or "").strip().lower()
        if reg and reg not in scope_id_by_region:
            scope_id_by_region[reg] = c["scope_id"]
        scope_cap_by_id[c["scope_id"]] = c["scope_cap_usd"]

    annotated: list[dict[str, Any]] = [
        {
            **c,
            "qualified": False,
            "per_dollar_score": None,
            "allocated_usd": Fraction(0),
            "unfunded_reason": c.get("elig11_block_reason") or "bundle_mode_not_selected",
        }
        for c in evaluated_candidates
    ]
    ann_by_sa = {(c["scope_id"], c["ad_variant_id"]): c for c in annotated}

    if abstain:
        for item in annotated:
            item["unfunded_reason"] = f"abstention:{abstain_reason}"
        allocs, unalloc = alloc_06_empty_allocation(budget_usd)
        return allocs, unalloc, annotated

    per_market_limits = [
        lim
        for lim in switch_bundle.get("extra_secondary_cap", {}).get("limits", [])
        if lim.get("scope_level") == "per_market"
    ]

    def _meets_sec(num: int, den: int, op: str, lim: Fraction) -> bool:
        if den <= 0:
            return False
        lhs = Fraction(num * 100)
        rhs = lim * Fraction(den)
        if op == "<=":
            return lhs <= rhs
        if op == ">=":
            return lhs >= rhs
        if op == "==":
            return lhs == rhs
        return False

    best_score: Optional[tuple[Any, ...]] = None
    best_legs: list[dict[str, Any]] = []
    best_option_labels: list[str] = []

    n_opts = len(options)
    for mask in range(1, 1 << n_opts):
        chosen = [options[i] for i in range(n_opts) if (mask >> i) & 1]
        chosen_labels = {o["label"] for o in chosen}
        if any(lbl in chosen_labels for o in chosen for lbl in o.get("overlaps_with", [])):
            continue

        valid = True
        total_spend = Fraction(0)
        total_outcomes = 0
        total_sec_num = 0
        total_sec_den = 0
        spend_by_scope: dict[str, Fraction] = {}
        spend_by_sa: dict[tuple[str, str], Fraction] = {}
        resolved_legs: list[dict[str, Any]] = []

        for opt in chosen:
            for leg in opt.get("legs", []):
                sid = scope_id_by_region.get(leg["scope_region"].strip().lower())
                aid = leg["ad_id"]
                if sid is None or (sid, aid) not in cand_by_sa:
                    valid = False
                    break
                cand = cand_by_sa[(sid, aid)]
                if cand.get("question_excluded") or cand.get("elig11_block_reason"):
                    valid = False
                    break
                l_spend: Fraction = leg["spend_usd"]
                l_outcomes = int(leg["projected_outcomes"])
                total_spend += l_spend
                total_outcomes += l_outcomes
                sec_n = int(leg["projected_sec_num"])
                sec_d = int(leg["projected_sec_den"])
                total_sec_num += sec_n
                total_sec_den += sec_d

                for pm in per_market_limits:
                    if not _meets_sec(sec_n, sec_d, pm["operator"], pm["limit_pct"]):
                        valid = False
                        break
                if not valid:
                    break

                spend_by_scope[sid] = spend_by_scope.get(sid, Fraction(0)) + l_spend
                spend_by_sa[(sid, aid)] = spend_by_sa.get((sid, aid), Fraction(0)) + l_spend
                if scope_cap_by_id[sid] is not None and spend_by_scope[sid] > scope_cap_by_id[sid]:
                    valid = False
                    break
                ad_cap = cand.get("ad_cap_usd")
                if ad_cap is not None and spend_by_sa[(sid, aid)] > ad_cap:
                    valid = False
                    break
                resolved_legs.append(
                    {
                        "option_label": opt["label"],
                        "scope_id": sid,
                        "scope_region": leg["scope_region"].strip(),
                        "ad_id": aid,
                        "spend_usd": l_spend,
                        "projected_outcomes": l_outcomes,
                        "projected_sec_num": sec_n,
                        "projected_sec_den": sec_d,
                    }
                )
            if not valid:
                break

        if not valid or total_spend > budget_usd:
            continue
        if not _meets_sec(total_sec_num, total_sec_den, sec_op, sec_limit):
            continue

        score = (total_outcomes, -total_spend, tuple(sorted(chosen_labels)))
        if best_score is None or score > best_score:
            best_score = score
            best_legs = resolved_legs
            best_option_labels = sorted(chosen_labels)

    if not best_legs:
        allocs, unalloc = alloc_06_empty_allocation(budget_usd)
        return allocs, unalloc, annotated

    agg_alloc: dict[tuple[str, str], Fraction] = {}
    agg_outcomes: dict[tuple[str, str], int] = {}
    for leg in best_legs:
        key = (leg["scope_id"], leg["ad_id"])
        agg_alloc[key] = agg_alloc.get(key, Fraction(0)) + leg["spend_usd"]
        agg_outcomes[key] = agg_outcomes.get(key, 0) + int(leg["projected_outcomes"])

    objective = request_ctx["objective"]
    allocations: list[dict[str, Any]] = []
    for (sid, aid), amt in sorted(agg_alloc.items()):
        proj_o = agg_outcomes[(sid, aid)]
        if (sid, aid) in ann_by_sa:
            item = ann_by_sa[(sid, aid)]
            item["qualified"] = True
            item["allocated_usd"] = amt
            item["unfunded_reason"] = None
            # OUT-02 bundle mode: funded leg decision_metrics report projected spend & projected outcomes
            item["spend_usd"] = amt
            item["qualifying_outcomes"] = proj_o
            existing_primary = dict(item.get("primary") or {})
            unit = existing_primary.get("unit") or ("count" if objective == "max_confirmed_outcomes" else "USD")
            if objective == "max_confirmed_outcomes":
                p_val: Optional[Fraction] = Fraction(proj_o)
            elif objective == "cost_per_outcome":
                p_val = (amt / Fraction(proj_o)) if proj_o > 0 else None
            else:
                p_val = existing_primary.get("raw_value")
            item["primary"] = {
                "name": existing_primary.get("name") or objective,
                "raw_value": p_val,
                "unit": unit,
                "status": "projected",
            }
            item["bundle_selected_options"] = best_option_labels
            item["bundle_legs"] = [l for l in best_legs if l["scope_id"] == sid and l["ad_id"] == aid]
        allocations.append(
            {
                "ad_variant_id": aid,
                "scope": {"scope_id": sid},
                "allocation_usd": amt,
            }
        )

    unallocated = alloc_05_unallocated(budget_usd, allocations)
    return allocations, unallocated, annotated


def alloc_04_greedy_fill(
    evaluated_candidates: list[dict[str, Any]],
    request_ctx: dict[str, Any],
    ambiguities: list[str],
    switch_bundle: Optional[dict[str, Any]] = None,
) -> tuple[list[dict[str, Any]], Fraction, list[dict[str, Any]]]:
    """ALLOC-04..08 / ABST-01: Dispatch bundle/block mode or rank passing candidates and fill greedily."""
    if switch_bundle and switch_bundle.get("bundle_mode", {}).get("enabled"):
        return alloc_08_select_bundle(evaluated_candidates, request_ctx, ambiguities, switch_bundle)
    if switch_bundle and switch_bundle.get("block_mode", {}).get("enabled"):
        return alloc_07_select_block(evaluated_candidates, request_ctx, ambiguities, switch_bundle)
    budget_usd: Fraction = request_ctx["budget_usd"]
    objective: str = request_ctx["objective"]
    operator: str = request_ctx["secondary_operator"]

    abstain, abstain_reason = abst_01_check_abstention(evaluated_candidates, ambiguities, switch_bundle)

    passing: list[dict[str, Any]] = []
    annotated: list[dict[str, Any]] = []

    for cand in evaluated_candidates:
        ok, fail_reason = alloc_01_qualifies(cand, objective, switch_bundle)
        item = {
            **cand,
            "qualified": ok,
            "per_dollar_score": alloc_02_score(cand, objective) if ok else None,
            "allocated_usd": Fraction(0),
            "unfunded_reason": fail_reason,
        }
        annotated.append(item)
        if ok:
            passing.append(item)

    if abstain:
        for item in passing:
            item["unfunded_reason"] = f"abstention:{abstain_reason}"
        allocs, unalloc = alloc_06_empty_allocation(budget_usd)
        return allocs, unalloc, annotated

    if budget_usd <= 0 or not passing:
        for item in passing:
            item["unfunded_reason"] = "zero_budget"
        allocs, unalloc = alloc_06_empty_allocation(budget_usd)
        return allocs, unalloc, annotated

    passing.sort(key=lambda c: alloc_03_sort_key(c, objective, operator))

    remaining_budget = budget_usd
    scope_remaining: dict[str, Optional[Fraction]] = {}
    ad_remaining: dict[tuple[str, str], Optional[Fraction]] = {}
    for item in passing:
        sid = item["scope_id"]
        aid = item["ad_variant_id"]
        if sid not in scope_remaining:
            scope_remaining[sid] = item["scope_cap_usd"]
        ad_remaining[(sid, aid)] = item["ad_cap_usd"]

    shared_groups: list[dict[str, Any]] = []
    if switch_bundle and switch_bundle.get("shared_ad_group_cap", {}).get("enabled"):
        for g in switch_bundle["shared_ad_group_cap"].get("groups", []):
            if g.get("active_cap_usd") is not None:
                shared_groups.append({"ad_ids": set(g["ad_ids"]), "remaining": g["active_cap_usd"]})

    allocations: list[dict[str, Any]] = []
    for item in passing:
        sid = item["scope_id"]
        aid = item["ad_variant_id"]
        s_rem = scope_remaining[sid]
        a_rem = ad_remaining[(sid, aid)]
        matching_groups = [g for g in shared_groups if aid in g["ad_ids"]]

        cap_parts = [remaining_budget]
        if s_rem is not None:
            cap_parts.append(s_rem)
        if a_rem is not None:
            cap_parts.append(a_rem)
        for g in matching_groups:
            cap_parts.append(g["remaining"])
        alloc = min(cap_parts)

        if alloc > 0:
            item["allocated_usd"] = alloc
            item["unfunded_reason"] = None
            remaining_budget -= alloc
            if s_rem is not None:
                scope_remaining[sid] = s_rem - alloc
            if a_rem is not None:
                ad_remaining[(sid, aid)] = a_rem - alloc
            for g in matching_groups:
                g["remaining"] -= alloc
            allocations.append(
                {
                    "ad_variant_id": aid,
                    "scope": {"scope_id": sid},
                    "allocation_usd": alloc,
                }
            )
        else:
            if remaining_budget <= 0:
                item["unfunded_reason"] = "budget_exhausted"
            elif s_rem is not None and s_rem <= 0:
                item["unfunded_reason"] = "scope_cap_exhausted"
            elif any(g["remaining"] <= 0 for g in matching_groups):
                item["unfunded_reason"] = "shared_ad_group_cap_exhausted"
            else:
                item["unfunded_reason"] = "ad_limit_exhausted"

    unallocated = alloc_05_unallocated(budget_usd, allocations)
    return allocations, unallocated, annotated
