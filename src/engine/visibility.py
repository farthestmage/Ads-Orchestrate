"""Stage 2: Visibility gates (VIS-01..VIS-05)."""

from __future__ import annotations

from typing import Any, Optional

from .loader import DatasetStore
from .templates import classify_ad_limit_reason, classify_measurement_definition


def vis_01_cutoff(request_ctx: dict[str, Any]) -> str:
    """VIS-01: Return inclusive YYYY-MM-DD decision cutoff date as_of."""
    return request_ctx["as_of"]


def vis_02_filter_tables(
    store: DatasetStore,
    case_id: str,
    as_of: str,
) -> dict[str, Any]:
    """VIS-02: Filter all case-relevant SQLite rows by their exact <= as_of date gate."""
    scopes = list(store.case_scopes_by_case.get(case_id, []))
    scope_ids = [s["scope_id"] for s in scopes]

    visible_deliveries: list[dict[str, Any]] = []
    for sid in scope_ids:
        for d in store.delivery_by_scope.get(sid, []):
            if d["delivery_date"] <= as_of:
                visible_deliveries.append(d)

    delivery_ids = [d["delivery_id"] for d in visible_deliveries]

    visible_outcomes: dict[str, list[dict[str, Any]]] = {}
    visible_secondaries: dict[str, list[dict[str, Any]]] = {}
    visible_ab_tests: dict[str, list[dict[str, Any]]] = {}
    visible_videos: dict[str, list[dict[str, Any]]] = {}
    for did in delivery_ids:
        outs = [o for o in store.outcome_by_delivery.get(did, []) if o["reported_on"] <= as_of]
        if outs:
            visible_outcomes[did] = outs
        secs = [s for s in store.secondary_by_delivery.get(did, []) if s["reported_on"] <= as_of]
        if secs:
            visible_secondaries[did] = secs
        abs_rows = [a for a in store.ab_tests_by_delivery.get(did, []) if a["reported_on"] <= as_of]
        if abs_rows:
            visible_ab_tests[did] = abs_rows
        vids = [v for v in store.video_by_delivery.get(did, []) if v["reported_on"] <= as_of]
        if vids:
            visible_videos[did] = vids

    # Ad limits across all (scope_id, ad_id) seen in case scopes
    visible_ad_limits: dict[tuple[str, str], list[dict[str, Any]]] = {}
    scope_set = set(scope_ids)
    for (sid, aid), rows in store.ad_limits_by_scope_ad.items():
        if sid in scope_set:
            vis = [r for r in rows if r["effective_on"] <= as_of and r["reported_on"] <= as_of]
            if vis:
                visible_ad_limits[(sid, aid)] = vis

    return {
        "scopes": scopes,
        "deliveries": visible_deliveries,
        "outcomes_by_delivery": visible_outcomes,
        "secondaries_by_delivery": visible_secondaries,
        "ad_limits_by_scope_ad": visible_ad_limits,
        "ab_tests_by_delivery": visible_ab_tests,
        "videos_by_delivery": visible_videos,
    }


def vis_03_latest_report(
    reports: list[dict[str, Any]],
    key_field: str,
) -> dict[str, dict[str, Any]]:
    """VIS-03: Select single latest visible row ordered by (reported_on DESC, report_id DESC).

    Never falls back to an earlier settled row when a newer visible row is NULL/pending.
    """
    latest: dict[str, dict[str, Any]] = {}
    for row in reports:
        k = row[key_field]
        cur = latest.get(k)
        if cur is None or (row["reported_on"], row["report_id"]) > (cur["reported_on"], cur["report_id"]):
            latest[k] = row
    return latest


def vis_03_latest_outcome_report(
    reports: list[dict[str, Any]],
    success_event: str,
    delivery_id: str,
    ambiguities: list[str],
) -> Optional[dict[str, Any]]:
    """VIS-03: Select latest qualifying outcome row after excluding non-qualifying exports.

    Excludes non-qualifying operational/dashboard/provisional exports BEFORE picking
    (reported_on DESC, report_id DESC). If all visible outcome rows are excluded,
    records an ambiguity and returns None so MET-03 marks primary unavailable.
    """
    event_rows = [r for r in reports if r.get("event") == success_event and r.get("stage") == "outcome"]
    if not event_rows:
        return None
    qualifying_rows = [
        r
        for r in event_rows
        if classify_measurement_definition(r.get("measurement_definition"))[0] != "non_qualifying_or_funnel"
    ]
    if not qualifying_rows:
        ambiguities.append(
            f"VIS-03 ({delivery_id}, {success_event}): all visible outcome_reports rows excluded as non-qualifying operational/dashboard/provisional exports."
        )
        return None
    return max(qualifying_rows, key=lambda r: (r["reported_on"], r["report_id"]))


def vis_04_is_unsettled(
    report_row: dict[str, Any],
    value_field: str,
    as_of: str,
) -> bool:
    """VIS-04: Return True when visible row value is NULL or settles_on > as_of."""
    if report_row.get(value_field) is None:
        return True
    settles_on = report_row.get("settles_on")
    if settles_on is not None and settles_on > as_of:
        return True
    return False


def vis_05_active_ad_limit(
    visible_limit_rows: list[dict[str, Any]],
    as_of: str,
    ambiguities: list[str],
) -> Optional[dict[str, Any]]:
    """VIS-05: Select active ad_limits row by (effective_on DESC, reported_on DESC, limit_id DESC)."""
    eligible = [
        r for r in visible_limit_rows
        if r["effective_on"] <= as_of and r["reported_on"] <= as_of
    ]
    if not eligible:
        return None
    chosen = max(eligible, key=lambda r: (r["effective_on"], r["reported_on"], r["limit_id"]))
    cat, norm = classify_ad_limit_reason(chosen.get("reason"))
    if cat == "unknown":
        ambiguities.append(
            f"Unrecognized ad_limits.reason template on {chosen['limit_id']}: {norm}"
        )
    return chosen
