"""Stage 3: Candidate eligibility, caps, and pooling (ELIG-01..05, POOL-01)."""

from __future__ import annotations

from collections import defaultdict
from fractions import Fraction
from typing import Any, Optional

from .loader import DatasetStore
from .templates import classify_assignment_method, classify_measurement_definition
from .visibility import vis_03_latest_outcome_report, vis_03_latest_report, vis_05_active_ad_limit


def elig_01_classify_scopes(
    scopes: list[dict[str, Any]],
    case_id: str,
) -> dict[str, list[dict[str, Any]]]:
    """ELIG-01: Classify case_scopes into eligible_client, closed_client, and peer."""
    eligible_client: list[dict[str, Any]] = []
    closed_client: list[dict[str, Any]] = []
    peer: list[dict[str, Any]] = []
    for s in scopes:
        if s["case_id"] is None:
            peer.append(s)
        elif s["case_id"] == case_id:
            if s["eligible"] == 1:
                eligible_client.append(s)
            else:
                closed_client.append(s)
    return {
        "eligible_client": eligible_client,
        "closed_client": closed_client,
        "peer": peer,
    }


def elig_02_is_client_ad(ad_row: Optional[dict[str, Any]]) -> bool:
    """ELIG-02: Only campaign ads (never peer ads) may be funded."""
    return ad_row is not None and ad_row.get("ad_source") == "campaign"


def elig_03_scope_pool_cap(scope_row: dict[str, Any]) -> Optional[Fraction]:
    """ELIG-03 / ELIG-04: Return shared scope spend pool (None if NULL on eligible=1, 0 if 0.0)."""
    raw = scope_row.get("max_spend_usd")
    if raw is None:
        return None
    return Fraction(str(raw))


def elig_05_remaining_capacity(active_limit: Optional[dict[str, Any]]) -> Optional[int]:
    """ELIG-05: Return remaining_capacity (unit count; only 0 blocks USD allocation)."""
    if active_limit is None:
        return None
    return active_limit.get("remaining_capacity")


def elig_04_resolve_caps(
    scope_row: dict[str, Any],
    active_limit: Optional[dict[str, Any]],
) -> tuple[Optional[Fraction], Optional[Fraction]]:
    """ELIG-04 / ELIG-05: Return (scope_cap_usd or None if uncapped, ad_cap_usd or None if uncapped)."""
    scope_cap = elig_03_scope_pool_cap(scope_row)
    if active_limit is None:
        return scope_cap, None
    rem_cap = elig_05_remaining_capacity(active_limit)
    max_spend = active_limit.get("max_spend_usd")
    if rem_cap == 0 or max_spend == 0 or max_spend is None:
        return scope_cap, Fraction(0)
    return scope_cap, Fraction(str(max_spend))


def pool_01_group_deliveries(
    store: DatasetStore,
    visible: dict[str, Any],
    eligible_scopes: list[dict[str, Any]],
    request_ctx: dict[str, Any],
    ambiguities: list[str],
) -> list[dict[str, Any]]:
    """POOL-01: Group visible campaign deliveries in eligible scopes by (scope_id, ad_id).

    Pools multiple deliveries if and only if all share the same event, compatible
    confirmed measurement_definition, and explicit disjoint/deduplicated ab_tests
    assignment_method. Otherwise refuses to pool and logs an explicit ambiguity.
    """
    as_of = request_ctx["as_of"]
    success_event = request_ctx["success_event"]
    secondary_metric = request_ctx["secondary_metric"]

    scope_by_id = {s["scope_id"]: s for s in eligible_scopes}
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)

    for d in visible["deliveries"]:
        sid = d["scope_id"]
        aid = d["ad_id"]
        if sid not in scope_by_id:
            continue
        ad_row = store.ads_by_id.get(aid)
        if not elig_02_is_client_ad(ad_row):
            continue
        grouped[(sid, aid)].append(d)

    candidates: list[dict[str, Any]] = []
    for (sid, aid), deliveries in sorted(grouped.items()):
        deliveries = sorted(deliveries, key=lambda r: (r["delivery_date"], r["delivery_id"]))
        scope_row = scope_by_id[sid]
        limit_rows = visible["ad_limits_by_scope_ad"].get((sid, aid), [])
        active_limit = vis_05_active_ad_limit(limit_rows, as_of, ambiguities)
        scope_cap, ad_cap = elig_04_resolve_caps(scope_row, active_limit)

        outcome_rows_selected: list[dict[str, Any]] = []
        secondary_rows_selected: list[dict[str, Any]] = []
        secondary_rows_by_metric: dict[str, list[dict[str, Any]]] = defaultdict(list)
        ab_rows_all: list[dict[str, Any]] = []
        for d in deliveries:
            did = d["delivery_id"]
            latest_out_row = vis_03_latest_outcome_report(
                visible["outcomes_by_delivery"].get(did, []),
                success_event,
                did,
                ambiguities,
            )
            if latest_out_row is not None:
                outcome_rows_selected.append(latest_out_row)
            latest_sec = vis_03_latest_report(
                visible["secondaries_by_delivery"].get(did, []), "metric"
            )
            for m_name, m_row in latest_sec.items():
                secondary_rows_by_metric[m_name].append(m_row)
            if secondary_metric in latest_sec:
                secondary_rows_selected.append(latest_sec[secondary_metric])
            ab_rows_all.extend(visible["ab_tests_by_delivery"].get(did, []))

        pool_safe = True
        pool_note: Optional[str] = None
        if len(deliveries) > 1:
            pool_safe, pool_note = _check_multi_delivery_pooling(
                sid, aid, deliveries, outcome_rows_selected, ab_rows_all, ambiguities
            )

        candidates.append(
            {
                "scope_id": sid,
                "scope_row": scope_row,
                "ad_variant_id": aid,
                "ad_row": store.ads_by_id[aid],
                "deliveries": deliveries,
                "outcome_reports": outcome_rows_selected,
                "secondary_reports": secondary_rows_selected,
                "secondary_reports_by_metric": dict(secondary_rows_by_metric),
                "ab_tests": ab_rows_all,
                "active_limit": active_limit,
                "scope_cap_usd": scope_cap,
                "ad_cap_usd": ad_cap,
                "pool_safe": pool_safe,
                "pool_note": pool_note,
            }
        )
    return candidates


def _has_open_check_or_dedup(text: Optional[str]) -> bool:
    """POOL-01: Detect open publisher check or open deduplication/reconciliation language."""
    tl = (text or "").lower()
    return any(
        kw in tl
        for kw in (
            "still open",
            "reconciliation pending",
            "had not been deduplicated",
            "not been deduplicated",
            "deduplication is still open",
            "publisher check",
        )
    )


def pool_01_check_multi_delivery_pooling(
    scope_id: str,
    ad_id: str,
    deliveries: list[dict[str, Any]],
    outcome_rows: list[dict[str, Any]],
    ab_rows: list[dict[str, Any]],
    ambiguities: list[str],
) -> tuple[bool, Optional[str]]:
    """Verify POOL-01 preconditions for pooling multiple deliveries in the same (scope_id, ad_id) or arm."""
    if not ab_rows:
        ambiguities.append(
            f"POOL-01 ({scope_id}, {ad_id}): multiple deliveries without ab_tests assignment_method confirmation; rulebook silent on non-ab_tests multi-delivery pairs, conservatively blocked."
        )
        return False, "missing_assignment_method"

    ab_cats = set()
    open_check_reasons: list[str] = []
    for a in ab_rows:
        am_text = a.get("assignment_method")
        cat, norm = classify_assignment_method(am_text)
        if cat == "unknown":
            ambiguities.append(
                f"Unrecognized ab_tests.assignment_method on {a['comparison_id']}/{a['arm_id']}: {norm}"
            )
        if _has_open_check_or_dedup(am_text):
            open_check_reasons.append(f"ab_tests:{a['comparison_id']}/{a['arm_id']}")
        ab_cats.add(cat)

    if "contaminated_prohibited" in ab_cats:
        ambiguities.append(
            f"POOL-01 ({scope_id}, {ad_id}): contaminated/overlapping deliveries prohibited from pooling; no initial-delivery fallback."
        )
        return False, "contaminated_prohibited"

    if open_check_reasons or "multi_delivery_unconfirmed" in ab_cats or "unknown" in ab_cats:
        ambiguities.append(
            f"POOL-01 ({scope_id}, {ad_id}): open publisher check / unconfirmed deduplication {sorted(ab_cats)}; pooling blocked."
        )
        return False, "unconfirmed_open_publisher_or_dedup"

    if len(outcome_rows) != len(deliveries):
        ambiguities.append(
            f"POOL-01 ({scope_id}, {ad_id}): not all deliveries have a visible outcome report for pooling."
        )
        return False, "missing_outcome_report_for_pooling"

    mdef_cats = set()
    for o in outcome_rows:
        mdef_text = o.get("measurement_definition")
        cat, norm = classify_measurement_definition(mdef_text)
        if cat == "unknown":
            ambiguities.append(
                f"Unrecognized measurement_definition on {o['report_id']}: {norm}"
            )
        if _has_open_check_or_dedup(mdef_text):
            open_check_reasons.append(f"outcome_report:{o['report_id']}")
        mdef_cats.add(cat)

    if open_check_reasons:
        ambiguities.append(
            f"POOL-01 ({scope_id}, {ad_id}): measurement_definition indicates open reconciliation/dedup ({', '.join(open_check_reasons)}); pooling blocked."
        )
        return False, "unconfirmed_open_publisher_or_dedup"

    if mdef_cats == {"pending_review"}:
        # Both batches are pending review without open publisher/dedup check; let MET-03 emit pending status.
        return True, "all_batches_pending_review"

    if mdef_cats != {"confirmed_outcome"}:
        ambiguities.append(
            f"POOL-01 ({scope_id}, {ad_id}): incompatible or non-confirmed measurement_definition categories {sorted(mdef_cats)}; pooling blocked."
        )
        return False, "incompatible_measurement_definition"

    distinct_scopes = {d.get("scope_id") for d in deliveries if d.get("scope_id") is not None}
    if len(distinct_scopes) > 1 and ab_cats != {"disjoint_reconciled"}:
        ambiguities.append(
            f"POOL-01 ({scope_id}, {ad_id}): cross-scope deliveries without explicit disjoint reconciliation; pooling blocked."
        )
        return False, "cross_scope_unconfirmed"

    if ab_cats == {"disjoint_reconciled"}:
        return True, "disjoint_reconciled"

    same_arm_keys = {(a["comparison_id"], a["arm_id"]) for a in ab_rows}
    covered_dels = {a["delivery_id"] for a in ab_rows}
    expected_dels = {d["delivery_id"] for d in deliveries}
    if ab_cats <= {"disjoint_reconciled", "single_arm_randomized"} and len(same_arm_keys) == 1 and covered_dels == expected_dels:
        return True, "same_arm_randomized_clause_b"

    ambiguities.append(
        f"POOL-01 ({scope_id}, {ad_id}): multi-delivery rows do not share a single randomized ab_tests arm; pooling blocked."
    )
    return False, "unconfirmed_disjoint_pooling"


_check_multi_delivery_pooling = pool_01_check_multi_delivery_pooling


def prec_01_apply_question_exclusions(
    candidates: list[dict[str, Any]],
    switch_bundle: Optional[dict[str, Any]],
    ambiguities: list[str],
) -> list[dict[str, Any]]:
    """PREC-01 / EXT-09: Apply question_exclusions (question can narrow, never widen)."""
    if not switch_bundle:
        return candidates
    q_excl = switch_bundle.get("question_exclusions", {})
    if not q_excl.get("enabled"):
        return candidates

    targets = q_excl.get("excluded_targets", [])
    for cand in candidates:
        cand["question_excluded"] = False
        reg = (cand.get("scope_row", {}).get("region") or "").strip().lower()
        sid = cand["scope_id"]
        aid = cand["ad_variant_id"]
        for t in targets:
            tt = t.get("target_type")
            val = (t.get("value") or "").strip()
            matched = (
                (tt == "region" and reg == val.lower())
                or (tt == "scope_id" and sid == val)
                or (tt == "ad_id" and aid == val)
            )
            if matched:
                cand["question_excluded"] = True
                cand["question_exclusion_quote"] = t.get("quote")
                ad_cap = cand.get("ad_cap_usd")
                s_cap = cand.get("scope_cap_usd")
                if (s_cap is None or s_cap > 0) and (ad_cap is None or ad_cap > 0):
                    ambiguities.append(
                        f"PREC-01 ({sid}, {aid}): question excludes {tt}='{val}' despite positive DB cap; applying stricter exclusion."
                    )
                break
    return candidates
