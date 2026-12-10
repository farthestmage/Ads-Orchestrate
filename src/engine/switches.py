"""Deterministic structured switch extraction (SW-01..SW-09) backed by CSV template tables."""

from __future__ import annotations

import re
from fractions import Fraction
from typing import Any, Optional

from .templates import (
    classify_ad_limit_reason,
    classify_question_sentence,
    detect_db_language_signals,
    detect_db_video_signals,
    get_ad_limit_switches,
    load_dataset_entities,
    split_question_sentences,
)

_WS_RE = re.compile(r"\s+")


def _normalize_ws(text: str) -> str:
    return _WS_RE.sub(" ", text.strip())


def _verify_quote(quote: str, question: str) -> bool:
    return bool(quote) and _normalize_ws(quote) in _normalize_ws(question)


def _extract_block_price_from_reason(reason: str) -> Optional[Fraction]:
    """Extract signed block amount from active ad_limits.reason when present."""
    m = re.search(r"Signed indivisible booking for the next flight:\s*\$(\d+(?:\.\d+)?)\s+total", reason, re.I)
    if m:
        return Fraction(m.group(1))
    m2 = re.search(r"Signed account finance terms for this full\s*\$(\d+(?:\.\d+)?)\s+booking", reason, re.I)
    if m2:
        return Fraction(m2.group(1))
    return None


def _extract_hidden_value_from_reason(reason: str) -> Optional[Fraction]:
    m = re.search(r"Contribution is \$(\d+(?:\.\d+)?) per qualifying order", reason, re.I)
    if m:
        return Fraction(m.group(1))
    m2 = re.search(r"contribution \$(\d+(?:\.\d+)?) before incentive", reason, re.I)
    if m2:
        return Fraction(m2.group(1))
    return None


def _parse_bundle_options(question: str, quotes: list[str]) -> list[dict[str, Any]]:
    """Parse discrete fixed booking options and overlap relationships from question text."""
    options: list[dict[str, Any]] = []
    sentences = split_question_sentences(question)

    # Standalone leg sentence: "<Region> <type>: spend $X on ad_Y in <Region> for N qualifying orders from M installs with K expected uninstall(s)."
    standalone_re = re.compile(
        r"^([^:]+):\s*spend\s+\$(\d+(?:\.\d+)?)\s+on\s+(ad_\d+)\s+in\s+(.+?)\s+for\s+(\d+)\s+qualifying orders\s+from\s+(\d+)\s+installs\s+with\s+(\d+)\s+expected uninstalls?\.$",
        re.I,
    )
    # Bundle leg sentence: "Two-market bundle: spend $X on <Region> ad_Y for N qualifying orders and $Y on <Region> ad_Z for M."
    bundle_re = re.compile(
        r"^([^:]+bundle[^:]*):\s*spend\s+\$(\d+(?:\.\d+)?)\s+on\s+(.+?)\s+(ad_\d+)\s+for\s+(\d+)\s+qualifying orders\s+and\s+\$(\d+(?:\.\d+)?)\s+on\s+(.+?)\s+(ad_\d+)\s+for\s+(\d+)\.$",
        re.I,
    )
    # Bundle secondary sentence: "The bundle projects K1 uninstall(s) from D1 <Region1> installs and K2 from D2 <Region2> installs."
    bundle_sec_re = re.compile(
        r"^The bundle projects\s+(\d+)\s+uninstalls?\s+from\s+(\d+)\s+(.+?)\s+installs\s+and\s+(\d+)\s+from\s+(\d+)\s+(.+?)\s+installs\.$",
        re.I,
    )

    bundle_sec_by_region: dict[str, tuple[int, int]] = {}
    for s in sentences:
        ms = bundle_sec_re.match(s)
        if ms:
            bundle_sec_by_region[ms.group(3).strip()] = (int(ms.group(1)), int(ms.group(2)))
            bundle_sec_by_region[ms.group(6).strip()] = (int(ms.group(4)), int(ms.group(5)))

    overlaps_both = any("bundle overlaps both standalone buys" in s.lower() for s in sentences)
    standalone_labels: list[str] = []

    for s in sentences:
        m1 = standalone_re.match(s)
        if m1:
            label = m1.group(1).strip()
            standalone_labels.append(label)
            options.append(
                {
                    "label": label,
                    "legs": [
                        {
                            "scope_region": m1.group(4).strip(),
                            "ad_id": m1.group(3).strip(),
                            "spend_usd": Fraction(m1.group(2)),
                            "projected_outcomes": int(m1.group(5)),
                            "projected_sec_num": int(m1.group(7)),
                            "projected_sec_den": int(m1.group(6)),
                        }
                    ],
                    "overlaps_with": [],
                    "quote": s,
                }
            )
            continue

        m2 = bundle_re.match(s)
        if m2:
            label = m2.group(1).strip()
            r1 = m2.group(3).strip()
            r2 = m2.group(7).strip()
            sec1 = bundle_sec_by_region.get(r1, (0, 0))
            sec2 = bundle_sec_by_region.get(r2, (0, 0))
            options.append(
                {
                    "label": label,
                    "legs": [
                        {
                            "scope_region": r1,
                            "ad_id": m2.group(4).strip(),
                            "spend_usd": Fraction(m2.group(2)),
                            "projected_outcomes": int(m2.group(5)),
                            "projected_sec_num": sec1[0],
                            "projected_sec_den": sec1[1],
                        },
                        {
                            "scope_region": r2,
                            "ad_id": m2.group(8).strip(),
                            "spend_usd": Fraction(m2.group(6)),
                            "projected_outcomes": int(m2.group(9)),
                            "projected_sec_num": sec2[0],
                            "projected_sec_den": sec2[1],
                        },
                    ],
                    "overlaps_with": [],
                    "quote": s,
                }
            )

    if overlaps_both:
        bundle_labels = [o["label"] for o in options if len(o["legs"]) > 1]
        for o in options:
            if o["label"] in bundle_labels:
                o["overlaps_with"] = list(standalone_labels)
            else:
                o["overlaps_with"] = list(bundle_labels)

    _ = quotes
    return options


def extract_case_switches(
    request_ctx: dict[str, Any],
    client_scopes: list[dict[str, Any]],
    candidate_ads: list[dict[str, Any]],
    active_limits: list[dict[str, Any]],
    ambiguities: list[str],
) -> dict[str, Any]:
    """Extract all template-table switches, DB signals, and typed Phase 2a switch payloads."""
    question = request_ctx.get("question") or ""
    as_of = request_ctx["as_of"]
    brands, regions = load_dataset_entities()

    sentences = split_question_sentences(question)
    rules_found: set[str] = set()
    quotes_by_rule: dict[str, list[str]] = {}
    unknown_templates: list[str] = []

    for sent in sentences:
        sw_list, norm, is_known = classify_question_sentence(sent, brands=brands, regions=regions)
        if not is_known:
            unknown_templates.append(f"question:{norm}")
            ambiguities.append(f"Unknown question template: {norm}")
            continue
        for rid in sw_list:
            rules_found.add(rid)
            if _verify_quote(sent, question):
                quotes_by_rule.setdefault(rid, []).append(sent)

    # Active ad_limits.reason classification
    active_limit_reasons: list[str] = []
    block_prices_by_sa: dict[tuple[str, str], dict[str, Any]] = {}
    reason_contributions: dict[str, dict[str, Any]] = {}

    for lim in active_limits:
        reason = lim.get("reason") or ""
        active_limit_reasons.append(reason)
        cat, _ = classify_ad_limit_reason(reason, brands=brands, regions=regions)
        sw_list, norm, is_known = get_ad_limit_switches(reason, brands=brands, regions=regions)
        if not is_known:
            unknown_templates.append(f"ad_limit:{norm}")
        for rid in sw_list:
            rules_found.add(rid)

        b_price = _extract_block_price_from_reason(reason)
        if b_price is not None:
            block_prices_by_sa[(lim["scope_id"], lim["ad_id"])] = {
                "reason_price": b_price,
                "limit_id": lim["limit_id"],
                "ad_limit_max_spend": Fraction(str(lim["max_spend_usd"])) if lim.get("max_spend_usd") is not None else None,
            }

        if cat in ("block_and_hidden_value", "hidden_value_revision"):
            val = _extract_hidden_value_from_reason(reason)
            if val is not None:
                reason_contributions[lim["ad_id"]] = {
                    "contribution_usd": val,
                    "effective_on": lim["effective_on"],
                    "already_net_of_incentive": False,
                    "source_id": lim["limit_id"],
                }

    # DB signals for MET-07, EXT-10 (language), EXT-11 (video)
    if request_ctx["objective"] == "net_value" and request_ctx["outcome_value_usd"] is None:
        rules_found.add("MET-07")

    lang_signals = detect_db_language_signals(client_scopes, candidate_ads)
    if lang_signals:
        rules_found.add("EXT-10")

    video_signals = detect_db_video_signals(active_limit_reasons)
    if video_signals:
        rules_found.add("EXT-11")

    # --- Build typed Phase 2a switch payloads ---

    # SW-01: block_mode (ALLOC-07)
    block_enabled = "ALLOC-07" in rules_found
    block_mode = {
        "enabled": block_enabled,
        "allow_partial": not block_enabled,
        "block_prices_by_sa": block_prices_by_sa,
        "evidence_quotes": quotes_by_rule.get("ALLOC-07", []),
    }

    # SW-02: bundle_mode (ALLOC-08)
    bundle_enabled = "ALLOC-08" in rules_found
    bundle_options = _parse_bundle_options(question, quotes_by_rule.get("ALLOC-08", [])) if bundle_enabled else []
    bundle_mode = {
        "enabled": bundle_enabled,
        "options": bundle_options,
        "cannot_prorate": bundle_enabled,
        "evidence_quotes": quotes_by_rule.get("ALLOC-08", []),
    }

    # SW-03: projection_needed (EXT-03)
    projection_needed = {
        "enabled": "EXT-03" in rules_found,
        "round_down": True,
        "evidence_quotes": quotes_by_rule.get("EXT-03", []),
    }

    # SW-04: hidden_per_ad_values (MET-07)
    per_ad_contributions: dict[str, dict[str, Any]] = dict(reason_contributions)
    q_already_net = any("already reflect returns and offer credits" in s.lower() for s in sentences)
    for sent in sentences:
        m = re.search(
            r"effective on (\d{4}-\d{2}-\d{2}) are \$(\d+(?:\.\d+)?) per qualifying unit for (ad_\d+) and \$(\d+(?:\.\d+)?) for (ad_\d+)",
            sent,
            re.I,
        )
        if m:
            eff_on = m.group(1)
            per_ad_contributions[m.group(3)] = {
                "contribution_usd": Fraction(m.group(2)),
                "effective_on": eff_on,
                "already_net_of_incentive": q_already_net,
                "source_id": request_ctx["case_id"],
            }
            per_ad_contributions[m.group(5)] = {
                "contribution_usd": Fraction(m.group(4)),
                "effective_on": eff_on,
                "already_net_of_incentive": q_already_net,
                "source_id": request_ctx["case_id"],
            }
    hidden_per_ad_values = {
        "enabled": "MET-07" in rules_found,
        "per_ad_contributions": per_ad_contributions,
        "evidence_quotes": quotes_by_rule.get("MET-07", []),
    }

    # SW-05: question_exclusions (EXT-09 / PREC-01)
    # Only region-wide closure templates exclude an entire region; route/dealer-specific
    # sentences ("The cheaper <REGION> <BRAND> dealer has stopped taking appointments.")
    # narrow a single route/ad (or corroborate ad_limits.max_spend_usd == 0), never the whole region.
    excluded_targets: list[dict[str, str]] = []
    for sent in sentences:
        if "EXT-09" not in classify_question_sentence(sent, brands=brands, regions=regions)[0]:
            continue
        sl = sent.lower()
        if any(p in sl for p in ("is closed for this buy", "run out of", "is out of ")):
            matched_regions = [reg for reg in regions if re.search(r"(?<!\w)" + re.escape(reg) + r"(?!\w)", sent)]
            for reg in matched_regions:
                excluded_targets.append({"target_type": "region", "value": reg, "quote": sent})
        elif "stopped taking" in sl:
            for m_ad in re.finditer(r"\b(ad_\d+)\b", sent):
                excluded_targets.append({"target_type": "ad_id", "value": m_ad.group(1), "quote": sent})
    question_exclusions = {
        "enabled": bool(excluded_targets),
        "excluded_targets": excluded_targets,
    }

    # SW-06: shared_ad_group_cap (ELIG-08)
    shared_groups: list[dict[str, Any]] = []
    if "ELIG-08" in rules_found:
        ad_ids: list[str] = []
        versions: list[dict[str, Any]] = []
        cap_quotes: list[str] = []
        for sent in sentences:
            mc = re.search(r"shared cap covers (ad_\d+) and (ad_\d+) together", sent, re.I)
            if mc:
                ad_ids = [mc.group(1), mc.group(2)]
                cap_quotes.append(sent)
            mv = re.search(r"shared cap published and effective on (\d{4}-\d{2}-\d{2}) (?:was|is) \$(\d+(?:\.\d+)?)", sent, re.I)
            if mv:
                versions.append({"effective_on": mv.group(1), "max_spend_usd": Fraction(mv.group(2))})
                cap_quotes.append(sent)
        if ad_ids and versions:
            visible_versions = [v for v in versions if v["effective_on"] <= as_of]
            active_cap = max(visible_versions, key=lambda v: v["effective_on"])["max_spend_usd"] if visible_versions else None
            shared_groups.append(
                {
                    "ad_ids": ad_ids,
                    "versions": versions,
                    "active_cap_usd": active_cap,
                    "evidence_quote": " ".join(cap_quotes),
                }
            )
    shared_ad_group_cap = {
        "enabled": bool(shared_groups),
        "groups": shared_groups,
    }

    # SW-07: min_confirmed_outcomes (ELIG-09)
    min_outcomes: Optional[int] = None
    min_quote: Optional[str] = None
    if "ELIG-09" in rules_found:
        for sent in sentences:
            mm = re.search(r"(?:at least|minimum)\s+(\d+)\s+confirmed outcomes?", sent, re.I)
            if mm:
                min_outcomes = int(mm.group(1))
                min_quote = sent
                break
    min_confirmed_outcomes = {
        "enabled": min_outcomes is not None,
        "min_outcomes": min_outcomes,
        "evidence_quote": min_quote,
    }

    # SW-08: extra_secondary_cap (ELIG-10 / MET-04)
    extra_limits: list[dict[str, Any]] = []
    if "ELIG-10" in rules_found:
        for sent in sentences:
            sl = sent.lower()
            m_mkt = re.search(r"also a (\d+(?:\.\d+)?)% .* in every funded market", sent, re.I)
            if m_mkt:
                extra_limits.append(
                    {
                        "metric": request_ctx["secondary_metric"],
                        "operator": "<=",
                        "limit_pct": Fraction(m_mkt.group(1)),
                        "scope_level": "per_market",
                        "quote": sent,
                    }
                )
                continue
            if "zero live-mode misroutes" in sl:
                extra_limits.append(
                    {
                        "metric": "live_mode_misrouting_rate",
                        "operator": "<=",
                        "limit_pct": Fraction(0),
                        "scope_level": "placement",
                        "quote": sent,
                    }
                )
                continue
            m_aud = re.search(r"audited rate must be at least (\d+(?:\.\d+)?)%", sent, re.I)
            if m_aud:
                extra_limits.append(
                    {
                        "metric": request_ctx["secondary_metric"],
                        "operator": ">=",
                        "limit_pct": Fraction(m_aud.group(1)),
                        "scope_level": "placement",
                        "quote": sent,
                    }
                )
    extra_secondary_cap = {
        "enabled": bool(extra_limits),
        "limits": extra_limits,
    }

    # SW-09: placement_creative_approval (ELIG-11 stub)
    elig_11_enabled = "ELIG-11" in rules_found
    placement_creative_approval = {
        "enabled": elig_11_enabled,
        "stub": True,
        "evidence_quotes": quotes_by_rule.get("ELIG-11", []),
    }

    return {
        "rules_triggered": sorted(rules_found),
        "unknown_templates": sorted(set(unknown_templates)),
        "db_language_signals": lang_signals,
        "db_video_signals": video_signals,
        "block_mode": block_mode,
        "bundle_mode": bundle_mode,
        "projection_needed": projection_needed,
        "hidden_per_ad_values": hidden_per_ad_values,
        "question_exclusions": question_exclusions,
        "shared_ad_group_cap": shared_ad_group_cap,
        "min_confirmed_outcomes": min_confirmed_outcomes,
        "extra_secondary_cap": extra_secondary_cap,
        "placement_creative_approval": placement_creative_approval,
    }
