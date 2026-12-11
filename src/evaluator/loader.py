"""Independent raw dataset and CSV loader (zero engine imports)."""

from __future__ import annotations

import csv
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class DatasetBundle:
    """In-memory index of all raw SQLite tables, briefs, media, and requests."""

    dataset_dir: Path
    requests_by_id: dict[str, dict[str, str]]
    request_order: list[str]
    ads_by_id: dict[str, dict[str, Any]]
    ads_by_campaign: dict[str, list[dict[str, Any]]]
    scopes_by_id: dict[str, dict[str, Any]]
    scopes_by_case: dict[str, list[dict[str, Any]]]
    peer_scopes: list[dict[str, Any]]
    deliveries_by_id: dict[str, dict[str, Any]]
    deliveries_by_scope: dict[str, list[dict[str, Any]]]
    deliveries_by_scope_ad: dict[tuple[str, str], list[dict[str, Any]]]
    outcome_reports_by_id: dict[str, dict[str, Any]]
    outcome_reports_by_delivery: dict[str, list[dict[str, Any]]]
    secondary_reports_by_id: dict[str, dict[str, Any]]
    secondary_reports_by_delivery: dict[str, list[dict[str, Any]]]
    ad_limits_by_id: dict[str, dict[str, Any]]
    ad_limits_by_scope_ad: dict[tuple[str, str], list[dict[str, Any]]]
    ab_tests_rows: list[dict[str, Any]]
    ab_tests_by_id: dict[str, list[dict[str, Any]]]
    ab_tests_by_delivery: dict[str, list[dict[str, Any]]]
    video_segments_by_id: dict[str, dict[str, Any]]
    video_segments_by_delivery: dict[str, list[dict[str, Any]]]
    brief_files: dict[str, Path] = field(default_factory=dict)
    brief_texts: dict[str, str] = field(default_factory=dict)
    media_files: set[str] = field(default_factory=set)


@dataclass
class OutputTable:
    """Raw output CSV table preserving exact header and row dicts."""

    header: list[str]
    rows: list[dict[str, str]]
    rows_by_case_id: dict[str, list[dict[str, str]]]


def _read_sqlite_rows(db_path: Path, table: str) -> list[dict[str, Any]]:
    uri = f"file:{db_path.resolve()}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    try:
        cur = con.execute(f"SELECT * FROM {table}")
        return [dict(row) for row in cur.fetchall()]
    finally:
        con.close()


APPROVAL_HEADER = (
    "case_id",
    "ad_id",
    "scope_id",
    "decision",
    "crop",
    "observation",
    "source_model",
)
VALID_APPROVAL_DECISIONS = {
    "approved",
    "not_approved",
    "approved_with_crop",
    "unverified",
    "not_required",
}


def load_approvals_csv(path: Path) -> dict[tuple[str, str, str], dict[str, str]]:
    """Load placement creative approvals CSV keyed by (case_id, ad_id, scope_id)."""
    with path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        if tuple(reader.fieldnames or ()) != APPROVAL_HEADER:
            raise ValueError(f"Unexpected approvals CSV header: {reader.fieldnames}")
        rows: dict[tuple[str, str, str], dict[str, str]] = {}
        for row in reader:
            key = (row["case_id"], row["ad_id"], row["scope_id"])
            decision = row["decision"] or "unverified"
            if key in rows or decision not in VALID_APPROVAL_DECISIONS:
                raise ValueError(f"Duplicate or invalid approval row for {key}: {decision!r}")
            rows[key] = {**row, "decision": decision}
        return rows


def load_output_csv(output_csv: Path) -> OutputTable:
    """Load an output CSV without modifying or repairing cells."""
    with output_csv.open("r", encoding="utf-8", newline="") as f:
        reader = csv.reader(f)
        try:
            header = next(reader)
        except StopIteration:
            return OutputTable(header=[], rows=[], rows_by_case_id={})

        rows: list[dict[str, str]] = []
        rows_by_case_id: dict[str, list[dict[str, str]]] = defaultdict(list)
        for raw_row in reader:
            row_dict: dict[str, str] = {}
            for idx, col_name in enumerate(header):
                row_dict[col_name] = raw_row[idx] if idx < len(raw_row) else ""
            if len(raw_row) != len(header):
                row_dict["__column_count_mismatch__"] = str(len(raw_row))
            rows.append(row_dict)
            cid = row_dict.get("case_id", "")
            rows_by_case_id[cid].append(row_dict)
        return OutputTable(header=header, rows=rows, rows_by_case_id=dict(rows_by_case_id))


def load_dataset(dataset_dir: Path, requests_csv: Path) -> DatasetBundle:
    """Load requests CSV, all 8 raw SQLite tables, briefs, and media paths."""
    with requests_csv.open("r", encoding="utf-8", newline="") as f:
        req_rows = list(csv.DictReader(f))
    requests_by_id: dict[str, dict[str, str]] = {}
    request_order: list[str] = []
    for row in req_rows:
        cid = row["case_id"]
        requests_by_id[cid] = row
        request_order.append(cid)

    ads_rows = _read_sqlite_rows(dataset_dir / "ads.sqlite", "ads")
    ads_by_id = {r["ad_id"]: r for r in ads_rows}
    ads_by_campaign: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in ads_rows:
        ads_by_campaign[r["campaign_id"]].append(r)

    scope_rows = _read_sqlite_rows(dataset_dir / "case_scopes.sqlite", "case_scopes")
    scopes_by_id = {r["scope_id"]: r for r in scope_rows}
    scopes_by_case: dict[str, list[dict[str, Any]]] = defaultdict(list)
    peer_scopes: list[dict[str, Any]] = []
    for r in scope_rows:
        if r["case_id"] is None:
            peer_scopes.append(r)
        else:
            scopes_by_case[r["case_id"]].append(r)

    delivery_rows = _read_sqlite_rows(dataset_dir / "delivery_report.sqlite", "delivery_report")
    deliveries_by_id = {r["delivery_id"]: r for r in delivery_rows}
    deliveries_by_scope: dict[str, list[dict[str, Any]]] = defaultdict(list)
    deliveries_by_scope_ad: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in delivery_rows:
        deliveries_by_scope[r["scope_id"]].append(r)
        deliveries_by_scope_ad[(r["scope_id"], r["ad_id"])].append(r)

    outcome_rows = _read_sqlite_rows(dataset_dir / "outcome_reports.sqlite", "outcome_reports")
    outcome_reports_by_id = {r["report_id"]: r for r in outcome_rows}
    outcome_reports_by_delivery: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in outcome_rows:
        outcome_reports_by_delivery[r["delivery_id"]].append(r)

    sec_rows = _read_sqlite_rows(dataset_dir / "secondary_reports.sqlite", "secondary_reports")
    secondary_reports_by_id = {r["report_id"]: r for r in sec_rows}
    secondary_reports_by_delivery: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in sec_rows:
        secondary_reports_by_delivery[r["delivery_id"]].append(r)

    limit_rows = _read_sqlite_rows(dataset_dir / "ad_limits.sqlite", "ad_limits")
    ad_limits_by_id = {r["limit_id"]: r for r in limit_rows}
    ad_limits_by_scope_ad: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in limit_rows:
        ad_limits_by_scope_ad[(r["scope_id"], r["ad_id"])].append(r)

    ab_rows = _read_sqlite_rows(dataset_dir / "ab_tests.sqlite", "ab_tests")
    ab_tests_by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    ab_tests_by_delivery: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in ab_rows:
        ab_tests_by_id[r["comparison_id"]].append(r)
        ab_tests_by_delivery[r["delivery_id"]].append(r)

    seg_rows = _read_sqlite_rows(
        dataset_dir / "video_segment_metrics.sqlite", "video_segment_metrics"
    )
    video_segments_by_id = {r["segment_report_id"]: r for r in seg_rows}
    video_segments_by_delivery: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in seg_rows:
        video_segments_by_delivery[r["delivery_id"]].append(r)

    brief_files: dict[str, Path] = {}
    brief_texts: dict[str, str] = {}
    briefs_dir = dataset_dir / "campaign_briefs"
    if briefs_dir.is_dir():
        for p in sorted(briefs_dir.glob("*.md")):
            brief_files[p.name] = p
            brief_files[p.stem] = p
            brief_texts[p.name] = p.read_text(encoding="utf-8")

    media_files: set[str] = set()
    media_dir = dataset_dir / "media"
    if media_dir.is_dir():
        for p in media_dir.rglob("*"):
            if p.is_file():
                rel = p.relative_to(dataset_dir).as_posix()
                media_files.add(rel)
                media_files.add(f"dataset/{rel}")

    return DatasetBundle(
        dataset_dir=dataset_dir,
        requests_by_id=requests_by_id,
        request_order=request_order,
        ads_by_id=ads_by_id,
        ads_by_campaign=dict(ads_by_campaign),
        scopes_by_id=scopes_by_id,
        scopes_by_case=dict(scopes_by_case),
        peer_scopes=peer_scopes,
        deliveries_by_id=deliveries_by_id,
        deliveries_by_scope=dict(deliveries_by_scope),
        deliveries_by_scope_ad=dict(deliveries_by_scope_ad),
        outcome_reports_by_id=outcome_reports_by_id,
        outcome_reports_by_delivery=dict(outcome_reports_by_delivery),
        secondary_reports_by_id=secondary_reports_by_id,
        secondary_reports_by_delivery=dict(secondary_reports_by_delivery),
        ad_limits_by_id=ad_limits_by_id,
        ad_limits_by_scope_ad=dict(ad_limits_by_scope_ad),
        ab_tests_rows=ab_rows,
        ab_tests_by_id=dict(ab_tests_by_id),
        ab_tests_by_delivery=dict(ab_tests_by_delivery),
        video_segments_by_id=video_segments_by_id,
        video_segments_by_delivery=dict(video_segments_by_delivery),
        brief_files=brief_files,
        brief_texts=brief_texts,
        media_files=media_files,
    )
