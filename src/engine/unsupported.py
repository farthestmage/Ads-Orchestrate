"""Deterministic detection of remaining unimplemented Phase 2b/2c rules.

Phase 2a implements ALLOC-07, ALLOC-08, EXT-03, ELIG-08, ELIG-09, ELIG-10,
MET-04, MET-07, question_exclusions (EXT-09), and the ELIG-11 stub.
Unsupported reporting now derives directly from the CSV template tables and
DB signals (no regex growth), reporting only unimplemented Phase 2b/2c rules
and UNRECOGNIZED_TEMPLATE alarms.
"""

from __future__ import annotations

from typing import Any, Iterable

from .templates import (
    classify_question_sentence,
    detect_db_language_signals,
    detect_db_video_signals,
    get_ad_limit_switches,
    split_question_sentences,
)

PHASE2A_IMPLEMENTED_RULES: frozenset[str] = frozenset(
    {
        "ALLOC-07",
        "ALLOC-08",
        "EXT-01",
        "EXT-02",
        "EXT-03",
        "EXT-04",
        "EXT-05",
        "EXT-06",
        "EXT-07",
        "EXT-08",
        "EXT-11",
        "EXT-12",
        "EXT-14",
        "ELIG-08",
        "ELIG-09",
        "ELIG-10",
        "ELIG-11",  # Stubbed in Phase 2a/2b
        "MET-04",
        "MET-07",
    }
)


def detect_unsupported_rules_from_switches(
    switch_bundle: dict[str, Any],
    has_unrecognized_template: bool = False,
) -> list[str]:
    """Return sorted Phase 2b/2c rule IDs not yet implemented in Phase 2a."""
    out: set[str] = set()
    for rid in switch_bundle.get("rules_triggered", []):
        if rid in PHASE2A_IMPLEMENTED_RULES:
            continue
        if rid == "EXT-09" and switch_bundle.get("question_exclusions", {}).get("enabled"):
            # question_exclusions is implemented in Phase 2a; only reopen/top-up advice remains.
            continue
        out.add(rid)
    if has_unrecognized_template or switch_bundle.get("unknown_templates"):
        out.add("UNRECOGNIZED_TEMPLATE")
    return sorted(out)


def detect_unsupported_rules(
    request: dict[str, Any],
    active_limit_reasons: Iterable[str],
    has_unrecognized_template: bool = False,
    client_scopes: Iterable[dict[str, Any]] = (),
    candidate_ads: Iterable[dict[str, Any]] = (),
) -> list[str]:
    """Standalone template-table detector for Phase 2b/2c unsupported rules."""
    found: set[str] = set()
    unknown = has_unrecognized_template

    for sent in split_question_sentences(request.get("question") or ""):
        sw_list, _, is_known = classify_question_sentence(sent)
        if not is_known:
            unknown = True
            continue
        for rid in sw_list:
            if rid not in PHASE2A_IMPLEMENTED_RULES:
                found.add(rid)

    reasons = list(active_limit_reasons)
    for reason in reasons:
        sw_list, _, is_known = get_ad_limit_switches(reason)
        if not is_known:
            unknown = True
            continue
        for rid in sw_list:
            if rid not in PHASE2A_IMPLEMENTED_RULES:
                found.add(rid)

    if detect_db_language_signals(client_scopes, candidate_ads):
        found.add("EXT-10")
    if detect_db_video_signals(reasons):
        found.add("EXT-11")
    if unknown:
        found.add("UNRECOGNIZED_TEMPLATE")
    return sorted(found)
