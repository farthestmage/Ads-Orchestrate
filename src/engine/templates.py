"""Data-backed template registries and DB signals for free-text columns and questions.

Loads the four canonical CSV tables from rules/template_tables/:
- question_sentences.csv
- ad_limit_reasons.csv
- measurement_definitions.csv
- assignment_methods.csv

Unseen normalized templates never pass silently: they return unknown/unrecognized
status and emit explicit alarms into trace_record['unknown_templates'] and ambiguities.
"""

from __future__ import annotations

import csv
import re
import sqlite3
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Optional

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TEMPLATE_DIR = _REPO_ROOT / "rules" / "template_tables"
_DEFAULT_DATASET_DIR = _REPO_ROOT / "dataset"

_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_MONTHS = r"(?:January|February|March|April|May|June|July|August|September|October|November|December)"
_DATE_TEXT_RE = re.compile(rf"\b{_MONTHS}\s+\d{{1,2}}(?:,\s*\d{{4}})?\b")
_USD_RE = re.compile(r"\$\d+(?:,\d{3})*(?:\.\d+)?")
_PCT_RE = re.compile(r"\b\d+(?:\.\d+)?%")
_ID_RE = re.compile(
    r"\b(?:ad|scope|delivery|ab-test|ad-limit|outcome-report|secondary-report|video-segment)_\d+\b"
)
_NUM_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.?!])\s+")


@lru_cache(maxsize=4)
def load_dataset_entities(dataset_dir: Optional[Path] = None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Load distinct brand and region names from SQLite (sorted longest-first)."""
    d_dir = dataset_dir or (_DEFAULT_DATASET_DIR if _DEFAULT_DATASET_DIR.is_dir() else Path.cwd() / "dataset")
    c_scopes = sqlite3.connect(f"file:{(d_dir / 'case_scopes.sqlite').resolve()}?mode=ro", uri=True)
    regions = tuple(
        sorted(
            {r[0] for r in c_scopes.execute("SELECT DISTINCT region FROM case_scopes WHERE region IS NOT NULL").fetchall()},
            key=len,
            reverse=True,
        )
    )
    c_scopes.close()

    c_ads = sqlite3.connect(f"file:{(d_dir / 'ads.sqlite').resolve()}?mode=ro", uri=True)
    brands = tuple(
        sorted(
            {r[0] for r in c_ads.execute("SELECT DISTINCT brand FROM ads WHERE brand IS NOT NULL").fetchall()},
            key=len,
            reverse=True,
        )
    )
    c_ads.close()
    return brands, regions


def normalize_template(
    text: Optional[str],
    normalize_names: bool = True,
    brands: Optional[Iterable[str]] = None,
    regions: Optional[Iterable[str]] = None,
) -> str:
    """Normalize dates, dollar amounts, percentages, IDs, brand/region names, and numbers."""
    if text is None:
        return "<NULL>"
    s = " ".join(text.strip().split())
    s = _DATE_RE.sub("<DATE>", s)
    s = _DATE_TEXT_RE.sub("<DATE_TEXT>", s)
    s = _USD_RE.sub("<USD>", s)
    s = _PCT_RE.sub("<PCT>", s)
    s = _ID_RE.sub("<ID>", s)
    if normalize_names:
        if brands is None or regions is None:
            def_brands, def_regions = load_dataset_entities()
            brands = def_brands if brands is None else brands
            regions = def_regions if regions is None else regions
        for b in brands:
            s = re.sub(r"(?<!\w)" + re.escape(b) + r"(?!\w)", "<BRAND>", s)
        for reg in regions:
            s = re.sub(r"(?<!\w)" + re.escape(reg) + r"(?!\w)", "<REGION>", s)
    s = _NUM_RE.sub("<NUM>", s)
    return s


def _parse_switches(raw: str) -> tuple[str, ...]:
    s = (raw or "").strip()
    if not s or s.lower() == "none":
        return ()
    return tuple(p.strip() for p in s.split(";") if p.strip() and p.strip().lower() != "none")


@lru_cache(maxsize=1)
def load_template_tables() -> dict[str, dict[str, Any]]:
    """Load all four CSV template tables into memory once."""
    q_map: dict[str, tuple[str, ...]] = {}
    with open(_TEMPLATE_DIR / "question_sentences.csv", "r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            q_map[row["normalized_template"]] = _parse_switches(row["switches"])

    lim_map: dict[str, tuple[str, tuple[str, ...]]] = {}
    with open(_TEMPLATE_DIR / "ad_limit_reasons.csv", "r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            lim_map[row["normalized_template"]] = (row["category"].strip(), _parse_switches(row["switches"]))

    mdef_map: dict[str, str] = {}
    with open(_TEMPLATE_DIR / "measurement_definitions.csv", "r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            mdef_map[row["normalized_template"]] = row["category"].strip()

    am_map: dict[str, str] = {}
    with open(_TEMPLATE_DIR / "assignment_methods.csv", "r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            am_map[row["normalized_template"]] = row["category"].strip()

    return {
        "question": q_map,
        "ad_limit": lim_map,
        "measurement_definition": mdef_map,
        "assignment_method": am_map,
    }


def split_question_sentences(question: str) -> list[str]:
    """Split request.question into trimmed non-empty sentences."""
    return [p.strip() for p in _SENTENCE_SPLIT_RE.split((question or "").strip()) if p.strip()]


def classify_question_sentence(
    sentence: str,
    brands: Optional[Iterable[str]] = None,
    regions: Optional[Iterable[str]] = None,
) -> tuple[tuple[str, ...], str, bool]:
    """Return (switches, normalized_template, is_known) for a single question sentence."""
    norm = normalize_template(sentence, normalize_names=True, brands=brands, regions=regions)
    q_map = load_template_tables()["question"]
    if norm in q_map:
        return q_map[norm], norm, True
    return (), norm, False


def classify_measurement_definition(text: Optional[str]) -> tuple[str, str]:
    """Return (category, normalized_template) for outcome_reports.measurement_definition."""
    norm = normalize_template(text, normalize_names=False)
    mdef_map = load_template_tables()["measurement_definition"]
    return mdef_map.get(norm, "unknown"), norm


def classify_assignment_method(
    text: Optional[str],
    brands: Optional[Iterable[str]] = None,
    regions: Optional[Iterable[str]] = None,
) -> tuple[str, str]:
    """Return (category, normalized_template) for ab_tests.assignment_method."""
    if text is None:
        return "unknown", "<NULL>"
    norm = normalize_template(text, normalize_names=True, brands=brands, regions=regions)
    am_map = load_template_tables()["assignment_method"]
    return am_map.get(norm, "unknown"), norm


def classify_ad_limit_reason(
    text: Optional[str],
    brands: Optional[Iterable[str]] = None,
    regions: Optional[Iterable[str]] = None,
) -> tuple[str, str]:
    """Return (category, normalized_template) for ad_limits.reason."""
    if text is None:
        return "unknown", "<NULL>"
    norm = normalize_template(text, normalize_names=True, brands=brands, regions=regions)
    lim_map = load_template_tables()["ad_limit"]
    if norm in lim_map:
        return lim_map[norm][0], norm
    return "unknown", norm


def get_ad_limit_switches(
    text: Optional[str],
    brands: Optional[Iterable[str]] = None,
    regions: Optional[Iterable[str]] = None,
) -> tuple[tuple[str, ...], str, bool]:
    """Return (switches, normalized_template, is_known) for ad_limits.reason."""
    if text is None:
        return (), "<NULL>", False
    norm = normalize_template(text, normalize_names=True, brands=brands, regions=regions)
    lim_map = load_template_tables()["ad_limit"]
    if norm in lim_map:
        return lim_map[norm][1], norm, True
    return (), norm, False


def detect_db_language_signals(
    client_scopes: Iterable[dict[str, Any]],
    candidate_ads: Iterable[dict[str, Any]],
) -> list[str]:
    """Detect EXT-10 DB language signals: non-en scope, 'Preferred language', or non-ASCII alphabetic copy."""
    signals: list[str] = []
    for s in client_scopes:
        lang = (s.get("language") or "").strip()
        if lang and not lang.lower().startswith("en"):
            signals.append(f"{s['scope_id']}:language={lang}")
        aud = (s.get("audience") or "").lower()
        if "preferred language" in aud:
            signals.append(f"{s['scope_id']}:preferred_language_in_audience")
    for ad in candidate_ads:
        text = (ad.get("ad_copy") or "") + " " + (ad.get("cta") or "")
        if any(ch.isalpha() and ord(ch) > 127 for ch in text):
            signals.append(f"{ad['ad_id']}:non_ascii_alphabetic_copy")
    return sorted(set(signals))


def detect_db_video_signals(active_limit_reasons: Iterable[str]) -> list[str]:
    """Detect EXT-11 DB video signals: playback/mute/silent/video-slot requirements in limit reasons."""
    signals: list[str] = []
    for reason in active_limit_reasons:
        switches, norm, is_known = get_ad_limit_switches(reason)
        rl = (reason or "").lower()
        if (is_known and "EXT-11" in switches) or any(
            kw in rl for kw in ("playback", "mute", "silent", "played portion", "footage that actually played", "video slot", "in the video itself")
        ):
            signals.append(norm)
    return sorted(set(signals))
