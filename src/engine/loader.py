"""Stage 1: Read CSV requests, SQLite tables (read-only), and campaign context."""

from __future__ import annotations

import csv
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Optional


@dataclass
class DatasetStore:
    """In-memory read-only snapshot of all dataset SQLite tables."""

    case_scopes_by_case: dict[Optional[str], list[dict[str, Any]]]
    case_scopes_by_id: dict[str, dict[str, Any]]
    ads_by_id: dict[str, dict[str, Any]]
    ads_by_campaign: dict[str, list[dict[str, Any]]]
    delivery_by_scope: dict[str, list[dict[str, Any]]]
    delivery_by_id: dict[str, dict[str, Any]]
    outcome_by_delivery: dict[str, list[dict[str, Any]]]
    secondary_by_delivery: dict[str, list[dict[str, Any]]]
    ad_limits_by_scope_ad: dict[tuple[str, str], list[dict[str, Any]]]
    ab_tests_by_delivery: dict[str, list[dict[str, Any]]]
    video_by_delivery: dict[str, list[dict[str, Any]]]


def _query_all(db_path: Path, sql: str) -> list[dict[str, Any]]:
    uri = f"file:{db_path.resolve()}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in con.execute(sql).fetchall()]
    finally:
        con.close()


def load_requests(requests_csv: str | Path) -> list[dict[str, Any]]:
    """Load request rows from marketing_requests.csv or sample_marketing_requests.csv."""
    with open(requests_csv, "r", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def load_tables(dataset_dir: str | Path) -> DatasetStore:
    """Load all SQLite tables from dataset_dir into indexed read-only structures."""
    root = Path(dataset_dir)

    case_scopes = _query_all(root / "case_scopes.sqlite", "SELECT * FROM case_scopes")
    ads = _query_all(root / "ads.sqlite", "SELECT * FROM ads")
    deliveries = _query_all(root / "delivery_report.sqlite", "SELECT * FROM delivery_report")
    outcomes = _query_all(root / "outcome_reports.sqlite", "SELECT * FROM outcome_reports")
    secondaries = _query_all(root / "secondary_reports.sqlite", "SELECT * FROM secondary_reports")
    limits = _query_all(root / "ad_limits.sqlite", "SELECT * FROM ad_limits")
    ab_tests = _query_all(root / "ab_tests.sqlite", "SELECT * FROM ab_tests")
    videos = _query_all(root / "video_segment_metrics.sqlite", "SELECT * FROM video_segment_metrics")

    case_scopes_by_case: dict[Optional[str], list[dict[str, Any]]] = defaultdict(list)
    case_scopes_by_id: dict[str, dict[str, Any]] = {}
    for row in case_scopes:
        case_scopes_by_case[row["case_id"]].append(row)
        case_scopes_by_id[row["scope_id"]] = row

    ads_by_id: dict[str, dict[str, Any]] = {}
    ads_by_campaign: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in ads:
        ads_by_id[row["ad_id"]] = row
        ads_by_campaign[row["campaign_id"]].append(row)

    delivery_by_scope: dict[str, list[dict[str, Any]]] = defaultdict(list)
    delivery_by_id: dict[str, dict[str, Any]] = {}
    for row in deliveries:
        delivery_by_scope[row["scope_id"]].append(row)
        delivery_by_id[row["delivery_id"]] = row

    outcome_by_delivery: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in outcomes:
        outcome_by_delivery[row["delivery_id"]].append(row)

    secondary_by_delivery: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in secondaries:
        secondary_by_delivery[row["delivery_id"]].append(row)

    ad_limits_by_scope_ad: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in limits:
        ad_limits_by_scope_ad[(row["scope_id"], row["ad_id"])].append(row)

    ab_tests_by_delivery: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in ab_tests:
        ab_tests_by_delivery[row["delivery_id"]].append(row)

    video_by_delivery: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in videos:
        video_by_delivery[row["delivery_id"]].append(row)

    return DatasetStore(
        case_scopes_by_case=dict(case_scopes_by_case),
        case_scopes_by_id=case_scopes_by_id,
        ads_by_id=ads_by_id,
        ads_by_campaign=dict(ads_by_campaign),
        delivery_by_scope=dict(delivery_by_scope),
        delivery_by_id=delivery_by_id,
        outcome_by_delivery=dict(outcome_by_delivery),
        secondary_by_delivery=dict(secondary_by_delivery),
        ad_limits_by_scope_ad=dict(ad_limits_by_scope_ad),
        ab_tests_by_delivery=dict(ab_tests_by_delivery),
        video_by_delivery=dict(video_by_delivery),
    )


def _to_fraction_or_none(raw: Optional[str]) -> Optional[Fraction]:
    s = str(raw or "").strip()
    return Fraction(s) if s else None


def prec_01_request_context(request: dict[str, Any]) -> dict[str, Any]:
    """PREC-01: Extract governing request parameters from CSV (overrides campaign briefs)."""
    budget = Fraction(str(request["budget_usd"]).strip())
    outcome_val = _to_fraction_or_none(request.get("outcome_value_usd"))
    incentive_val = _to_fraction_or_none(request.get("incentive_cost_usd")) or Fraction(0)
    sec_limit = Fraction(str(request["secondary_limit_pct"]).strip())
    return {
        "case_id": request["case_id"],
        "campaign_id": request["campaign_id"],
        "as_of": request["as_of"].strip(),
        "decision_deadline": (request.get("decision_deadline") or "").strip(),
        "budget_usd": budget,
        "objective": request["objective"].strip(),
        "success_event": request["success_event"].strip(),
        "outcome_value_usd": outcome_val,
        "incentive_cost_usd": incentive_val,
        "secondary_metric": request["secondary_metric"].strip(),
        "secondary_operator": request["secondary_operator"].strip(),
        "secondary_limit_pct": sec_limit,
        "question": request.get("question") or "",
    }
