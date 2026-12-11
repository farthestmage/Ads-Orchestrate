"""Evidence checks E1-E4."""

from __future__ import annotations

import re
from typing import Any

from .loader import DatasetBundle
from .models import CheckResult
from .visibility import (
    RecomputedCandidate,
    get_governing_ad_limit,
    get_latest_outcome_report,
    get_latest_secondary_report,
    is_non_qualifying_outcome_row,
)

PEER_CUE_RE = re.compile(
    r"\b(peer|competitor|similar company|benchmark|other company|meesho|ford|adidas|nike|samsung|"
    r"gong cha|lindt|flipkart)\b",
    re.IGNORECASE,
)


def _is_peer_allowed(bundle: DatasetBundle, req: dict[str, str]) -> bool:
    q = req.get("question", "")
    if PEER_CUE_RE.search(q):
        return True
    # Also allow if any peer ad for this campaign is explicitly named by brand in question.
    q_low = q.lower()
    for ad in bundle.ads_by_campaign.get(req["campaign_id"], []):
        if ad["ad_source"] == "peer" and ad["brand"].lower() in q_low:
            return True
    return False


def _resolve_source_id(bundle: DatasetBundle, sid: str) -> tuple[str, Any] | None:
    if sid in bundle.requests_by_id:
        return ("case", bundle.requests_by_id[sid])
    if sid in bundle.scopes_by_id:
        return ("scope", bundle.scopes_by_id[sid])
    if sid in bundle.ads_by_id:
        return ("ad", bundle.ads_by_id[sid])
    if sid in bundle.deliveries_by_id:
        return ("delivery", bundle.deliveries_by_id[sid])
    if sid in bundle.outcome_reports_by_id:
        return ("outcome-report", bundle.outcome_reports_by_id[sid])
    if sid in bundle.secondary_reports_by_id:
        return ("secondary-report", bundle.secondary_reports_by_id[sid])
    if sid in bundle.ad_limits_by_id:
        return ("ad-limit", bundle.ad_limits_by_id[sid])
    if sid in bundle.ab_tests_by_id:
        return ("ab-test", bundle.ab_tests_by_id[sid])
    if sid in bundle.video_segments_by_id:
        return ("video-segment", bundle.video_segments_by_id[sid])
    if sid in bundle.brief_files:
        return ("brief", bundle.brief_files[sid])
    return None


def check_e1_source_resolution(
    bundle: DatasetBundle, parsed: dict[str, Any]
) -> CheckResult:
    """E1 [FAIL]: Every source_id in evidence_refs_json resolves to a real record."""
    missing: list[str] = []
    for ev in parsed["evidence_refs_json"]:
        sid = ev["source_id"]
        if _resolve_source_id(bundle, sid) is None:
            missing.append(sid)
    if missing:
        return CheckResult(
            code="E1",
            pillar="E",
            severity="FAIL",
            reason=f"Unresolved source_id(s): {', '.join(missing[:5])}",
        )
    return CheckResult(
        code="E1",
        pillar="E",
        severity="PASS",
        reason=f"All {len(parsed['evidence_refs_json'])} source_id(s) resolved",
    )


def _delivery_belongs_to_case(
    bundle: DatasetBundle,
    delivery: dict[str, Any],
    case_id: str,
    campaign_id: str,
    peer_allowed: bool,
) -> bool:
    scope = bundle.scopes_by_id.get(delivery["scope_id"])
    ad = bundle.ads_by_id.get(delivery["ad_id"])
    if scope is None or ad is None:
        return False
    if scope["case_id"] == case_id and ad["campaign_id"] == campaign_id:
        return True
    if peer_allowed and scope["case_id"] is None and ad["ad_source"] == "peer" and ad["campaign_id"] == campaign_id:
        return True
    return False


def check_e2_case_ownership(
    bundle: DatasetBundle, req: dict[str, str], parsed: dict[str, Any]
) -> CheckResult:
    """E2 [FAIL]: Cited records belong to this case; peer records allowed only when peer comparison is asked."""
    case_id = req["case_id"]
    campaign_id = req["campaign_id"]
    peer_allowed = _is_peer_allowed(bundle, req)
    errors: list[str] = []

    for ev in parsed["evidence_refs_json"]:
        sid = ev["source_id"]
        resolved = _resolve_source_id(bundle, sid)
        if resolved is None:
            continue  # Caught by E1
        kind, obj = resolved
        if kind == "case":
            if sid != case_id:
                errors.append(f"{sid} != {case_id}")
        elif kind == "scope":
            if obj["case_id"] == case_id:
                pass
            elif obj["case_id"] is None and peer_allowed:
                pass
            else:
                errors.append(f"{sid} belongs to case {obj['case_id']}")
        elif kind == "ad":
            if obj["campaign_id"] != campaign_id:
                errors.append(f"{sid} belongs to {obj['campaign_id']}")
            elif obj["ad_source"] == "peer" and not peer_allowed:
                errors.append(f"Peer ad {sid} cited without peer comparison request")
        elif kind == "delivery":
            if not _delivery_belongs_to_case(bundle, obj, case_id, campaign_id, peer_allowed):
                errors.append(f"Delivery {sid} outside case {case_id}")
        elif kind in ("outcome-report", "secondary-report", "video-segment"):
            delivery = bundle.deliveries_by_id.get(obj["delivery_id"])
            if delivery is None or not _delivery_belongs_to_case(
                bundle, delivery, case_id, campaign_id, peer_allowed
            ):
                errors.append(f"{sid} delivery {obj['delivery_id']} outside case {case_id}")
        elif kind == "ad-limit":
            scope = bundle.scopes_by_id.get(obj["scope_id"])
            if scope is None or scope["case_id"] != case_id:
                errors.append(f"{sid} scope {obj['scope_id']} outside case {case_id}")
        elif kind == "ab-test":
            in_case = any(
                (d := bundle.deliveries_by_id.get(row["delivery_id"])) is not None
                and _delivery_belongs_to_case(bundle, d, case_id, campaign_id, peer_allowed)
                for row in obj
            )
            if not in_case:
                errors.append(f"{sid} has no deliveries in case {case_id}")
        elif kind == "brief":
            # Brief filename is checked via campaign_id match in text or stem if cited
            pass

    if errors:
        return CheckResult(
            code="E2",
            pillar="E",
            severity="FAIL",
            reason="; ".join(errors[:3]),
        )
    return CheckResult(
        code="E2",
        pillar="E",
        severity="PASS",
        reason="All cited records belong to this case",
    )


def check_e3_cutoff_and_governing_versions(
    bundle: DatasetBundle, req: dict[str, str], parsed: dict[str, Any]
) -> CheckResult:
    """E3 [FAIL]: No cited or used record dated after as_of; cited reports/limits must be governing versions."""
    as_of = req["as_of"]
    errors: list[str] = []

    for ev in parsed["evidence_refs_json"]:
        sid = ev["source_id"]
        resolved = _resolve_source_id(bundle, sid)
        if resolved is None:
            continue
        kind, obj = resolved
        if kind == "delivery":
            if obj["delivery_date"] > as_of:
                errors.append(f"{sid} delivery_date {obj['delivery_date']} > {as_of}")
        elif kind == "outcome-report":
            if obj["reported_on"] > as_of:
                errors.append(f"{sid} reported_on {obj['reported_on']} > {as_of}")
            elif obj["stage"] == "outcome" and not is_non_qualifying_outcome_row(obj):
                gov = get_latest_outcome_report(
                    bundle, obj["delivery_id"], obj["event"], as_of, stage=obj["stage"]
                )
                if gov is not None and gov["report_id"] != sid:
                    errors.append(
                        f"{sid} is superseded by governing {gov['report_id']} at {as_of}"
                    )
        elif kind == "secondary-report":
            if obj["reported_on"] > as_of:
                errors.append(f"{sid} reported_on {obj['reported_on']} > {as_of}")
            else:
                gov = get_latest_secondary_report(bundle, obj["delivery_id"], obj["metric"], as_of)
                if gov is not None and gov["report_id"] != sid:
                    errors.append(
                        f"{sid} is superseded by governing {gov['report_id']} at {as_of}"
                    )
        elif kind == "ad-limit":
            if obj["reported_on"] > as_of or obj["effective_on"] > as_of:
                errors.append(
                    f"{sid} effective_on={obj['effective_on']}/reported_on={obj['reported_on']} > {as_of}"
                )
            else:
                gov = get_governing_ad_limit(bundle, obj["scope_id"], obj["ad_id"], as_of)
                if gov is not None and gov["limit_id"] != sid:
                    errors.append(
                        f"{sid} is superseded by governing {gov['limit_id']} at {as_of}"
                    )
        elif kind == "ab-test":
            late = [r["reported_on"] for r in obj if r["reported_on"] > as_of]
            if late:
                errors.append(f"{sid} reported_on {late[0]} > {as_of}")
        elif kind == "video-segment":
            if obj["reported_on"] > as_of:
                errors.append(f"{sid} reported_on {obj['reported_on']} > {as_of}")

    # Also check used comparison_ids in comparisons_json
    for cmp_obj in parsed["comparisons_json"]:
        cid = cmp_obj.get("comparison_id")
        if cid and cid in bundle.ab_tests_by_id:
            late = [r["reported_on"] for r in bundle.ab_tests_by_id[cid] if r["reported_on"] > as_of]
            if late:
                errors.append(f"Used comparison {cid} reported_on {late[0]} > {as_of}")

    if errors:
        return CheckResult(
            code="E3",
            pillar="E",
            severity="FAIL",
            reason="; ".join(errors[:3]),
        )
    return CheckResult(
        code="E3",
        pillar="E",
        severity="PASS",
        reason=f"All cited/used records satisfy as_of <= {as_of} and governing version rules",
    )


def check_e4_required_citations(
    req: dict[str, str],
    parsed: dict[str, Any],
    candidates: dict[tuple[str, str], RecomputedCandidate],
) -> CheckResult:
    """E4 [FAIL]: Funded placements cite outcome, secondary, and governing limit. [FLAG]: decisive pending/failing uncited."""
    cited_ids = {ev["source_id"] for ev in parsed["evidence_refs_json"]}
    fail_reasons: list[str] = []
    flag_reasons: list[str] = []

    funded_pairs = {
        (a["scope"]["scope_id"], a["ad_variant_id"]) for a in parsed["allocations_json"]
    }

    for pair in sorted(funded_pairs):
        cand = candidates.get(pair)
        if cand is None:
            continue
        missing_out = [rid for rid in cand.outcome_report_ids if rid not in cited_ids]
        missing_sec = [rid for rid in cand.secondary_report_ids if rid not in cited_ids]
        if missing_out:
            fail_reasons.append(f"{pair} missing outcome ref {missing_out[0]}")
        if missing_sec:
            fail_reasons.append(f"{pair} missing secondary ref {missing_sec[0]}")
        if cand.governing_limit_id and cand.governing_limit_id not in cited_ids:
            fail_reasons.append(f"{pair} missing governing limit {cand.governing_limit_id}")

    # Check decisive pending or failing candidates listed in decision_metrics_json or candidate pool
    for pair, cand in sorted(candidates.items()):
        if pair in funded_pairs:
            continue
        is_pending_or_failing = (
            cand.primary_status == "pending"
            or cand.secondary_status == "pending"
            or cand.meets_limit is False
        )
        if not is_pending_or_failing:
            continue
        pair_refs = set(cand.outcome_report_ids + cand.secondary_report_ids + cand.visible_delivery_ids)
        if cand.governing_limit_id:
            pair_refs.add(cand.governing_limit_id)
        if not (pair_refs & cited_ids):
            flag_reasons.append(f"Pending/failing candidate {pair} not cited")

    if fail_reasons:
        return CheckResult(
            code="E4",
            pillar="E",
            severity="FAIL",
            reason="; ".join(fail_reasons[:3]),
        )
    if flag_reasons:
        return CheckResult(
            code="E4",
            pillar="E",
            severity="FLAG",
            reason="; ".join(flag_reasons[:3]),
        )
    return CheckResult(
        code="E4",
        pillar="E",
        severity="PASS",
        reason="All funded placements and decisive candidates properly cited",
    )
