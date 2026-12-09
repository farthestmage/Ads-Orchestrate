"""CLI entry point for Phase 1 deterministic marketing-allocation engine."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from fractions import Fraction
from pathlib import Path
from typing import Any

# Ensure src/ is importable regardless of cwd or direct script invocation.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "engine"

from .allocation import alloc_04_greedy_fill
from .candidates import elig_01_classify_scopes, pool_01_group_deliveries, prec_01_apply_question_exclusions
from .extras import (
    ext_01_analyze_tolerance,
    ext_02_analyze_pending_counterfactual,
    ext_04_analyze_per_100,
    ext_05_build_proposed_test,
    ext_06_analyze_test_feasibility,
    ext_07_analyze_completed_tests,
    ext_08_analyze_peer_benchmarks,
    ext_11_analyze_video_segments,
    ext_12_analyze_attribution_and_caveats,
    ext_14_analyze_uncertainty_bounds,
)
from .loader import DatasetStore, load_requests, load_tables, prec_01_request_context
from .metrics import evaluate_candidate_metrics
from .switches import extract_case_switches
from .templates import classify_ad_limit_reason, classify_measurement_definition
from .unsupported import detect_unsupported_rules_from_switches
from .visibility import vis_01_cutoff, vis_02_filter_tables, vis_05_active_ad_limit
from .writer import out_01_format_number, out_01_format_row, write_output_csv


def _build_evidence_refs(
    request_ctx: dict[str, Any],
    eligible_scopes: list[dict[str, Any]],
    closed_scopes: list[dict[str, Any]],
    annotated_candidates: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """Construct exact dataset ID evidence references from retrieved case records."""
    refs: list[dict[str, str]] = []
    seen: set[str] = set()

    def _add(source_id: str, detail: str) -> None:
        if source_id not in seen:
            seen.add(source_id)
            refs.append({"source_id": source_id, "detail": detail})

    _add(
        request_ctx["case_id"],
        f"Objective={request_ctx['objective']}, budget=${out_01_format_number(request_ctx['budget_usd'])}, "
        f"as_of={request_ctx['as_of']}, guardrail={request_ctx['secondary_metric']} "
        f"{request_ctx['secondary_operator']} {out_01_format_number(request_ctx['secondary_limit_pct'])}%.",
    )

    for s in eligible_scopes:
        _add(
            s["scope_id"],
            f"Eligible client scope ({s.get('region') or s.get('country')}); max_spend_usd={s.get('max_spend_usd')}.",
        )
    for s in closed_scopes:
        _add(
            s["scope_id"],
            f"Ineligible client scope ({s.get('region') or s.get('country')}); eligible={s.get('eligible')}.",
        )

    for cand in annotated_candidates:
        for d in cand["deliveries"]:
            _add(
                d["delivery_id"],
                f"{d['ad_id']} in {d['scope_id']} on {d['delivery_date']}, spend=${d['spend_usd']}.",
            )
        for o in cand["outcome_reports"]:
            _add(
                o["report_id"],
                f"Outcome event={o['event']} count={o['count']} reported_on={o['reported_on']}.",
            )
        for sec in cand["secondary_reports"]:
            _add(
                sec["report_id"],
                f"Secondary metric={sec['metric']} {sec['numerator']}/{sec['denominator']} reported_on={sec['reported_on']}.",
            )
        lim = cand.get("active_limit")
        if lim is not None:
            _add(
                lim["limit_id"],
                f"Active ad limit max_spend_usd={lim['max_spend_usd']} remaining_capacity={lim['remaining_capacity']} effective_on={lim['effective_on']}.",
            )
        for ab in cand.get("ab_tests", []):
            _add(
                ab["comparison_id"],
                f"AB test {ab['comparison_id']} {ab['arm_id']} reported_on={ab['reported_on']}.",
            )

    return refs


def process_case(
    request_row: dict[str, Any], store: DatasetStore, *, phase2c=None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run all Phase 1 deterministic stages for one request, returning (facts_bundle, trace_record)."""
    request_ctx = prec_01_request_context(request_row)
    case_id = request_ctx["case_id"]
    as_of = vis_01_cutoff(request_ctx)
    ambiguities: list[str] = []

    visible = vis_02_filter_tables(store, case_id, as_of)
    classified_scopes = elig_01_classify_scopes(visible["scopes"], case_id)
    eligible_scopes = classified_scopes["eligible_client"]
    closed_scopes = classified_scopes["closed_client"]

    raw_candidates = pool_01_group_deliveries(
        store, visible, eligible_scopes, request_ctx, ambiguities
    )
    active_limits_by_id: dict[str, dict[str, Any]] = {
        cand["active_limit"]["limit_id"]: cand["active_limit"]
        for cand in raw_candidates
        if cand.get("active_limit") is not None
    }
    for rows in visible["ad_limits_by_scope_ad"].values():
        al = vis_05_active_ad_limit(rows, as_of, [])
        if al is not None and al["limit_id"] not in active_limits_by_id:
            active_limits_by_id[al["limit_id"]] = al
    active_limits = list(active_limits_by_id.values())
    candidate_ads = [cand["ad_row"] for cand in raw_candidates if cand.get("ad_row") is not None]
    switch_bundle = extract_case_switches(
        request_ctx, eligible_scopes + closed_scopes, candidate_ads, active_limits, ambiguities
    )
    prec_01_apply_question_exclusions(raw_candidates, switch_bundle, ambiguities)
    approval_rows = (
        phase2c.use_approvals(request_ctx, raw_candidates, switch_bundle, visible)
        if phase2c is not None else []
    )
    evaluated = [evaluate_candidate_metrics(c, request_ctx, ambiguities, switch_bundle) for c in raw_candidates]
    allocations, unallocated, annotated = alloc_04_greedy_fill(evaluated, request_ctx, ambiguities, switch_bundle)

    unknown_templates = list(switch_bundle["unknown_templates"])
    has_unknown_tpl = bool(unknown_templates)
    for cand in annotated:
        for o in cand["outcome_reports"]:
            cat, norm = classify_measurement_definition(o.get("measurement_definition"))
            if cat == "unknown":
                has_unknown_tpl = True
                unknown_templates.append(f"measurement_definition:{norm}")

    unsupported = detect_unsupported_rules_from_switches(
        switch_bundle, has_unrecognized_template=has_unknown_tpl
    )

    formatted_allocs = [
        {
            "ad_variant_id": a["ad_variant_id"],
            "scope": dict(a["scope"]),
            "allocation_usd": out_01_format_number(a["allocation_usd"]),
        }
        for a in allocations
    ]

    formatted_candidates: list[dict[str, Any]] = []
    for c in annotated:
        p = c["primary"]
        s = c["secondary"]
        formatted_candidates.append(
            {
                "ad_variant_id": c["ad_variant_id"],
                "scope_id": c["scope_id"],
                "region": c["scope_row"].get("region"),
                "spend_usd": out_01_format_number(c["spend_usd"]),
                "qualifying_outcomes": c["qualifying_outcomes"],
                "primary": {
                    "name": p["name"],
                    "value": out_01_format_number(p["raw_value"]),
                    "unit": p["unit"],
                    "status": p["status"],
                },
                "secondary": {
                    "name": s["name"],
                    "value": out_01_format_number(s["raw_value"]),
                    "unit": s["unit"],
                    "status": s["status"],
                    "operator": s["operator"],
                    "limit": out_01_format_number(s["limit"]),
                    "meets_limit": s["meets_limit"],
                    "numerator": s["numerator"],
                    "denominator": s["denominator"],
                },
                "scope_cap_usd": out_01_format_number(c["scope_cap_usd"]),
                "ad_cap_usd": out_01_format_number(c["ad_cap_usd"]),
                "qualified": c["qualified"],
                "allocated_usd": out_01_format_number(c["allocated_usd"]),
                "unfunded_reason": c["unfunded_reason"],
            }
        )

    evidence_refs = _build_evidence_refs(request_ctx, eligible_scopes, closed_scopes, annotated)

    ext_07_res = ext_07_analyze_completed_tests(
        store=store,
        visible=visible,
        request_ctx=request_ctx,
        switch_bundle=switch_bundle,
    )
    ext_11_res = ext_11_analyze_video_segments(
        store=store,
        visible=visible,
        switch_bundle=switch_bundle,
    )
    ext_12_res = ext_12_analyze_attribution_and_caveats(
        store=store,
        visible=visible,
        request_ctx=request_ctx,
        switch_bundle=switch_bundle,
    )
    ext_08_res = ext_08_analyze_peer_benchmarks(
        store=store,
        visible=visible,
        request_ctx=request_ctx,
        switch_bundle=switch_bundle,
    )
    ext_01_res = ext_01_analyze_tolerance(
        annotated_candidates=annotated,
        request_ctx=request_ctx,
        switch_bundle=switch_bundle,
    )
    ext_02_res = ext_02_analyze_pending_counterfactual(
        annotated_candidates=annotated,
        request_ctx=request_ctx,
        switch_bundle=switch_bundle,
    )
    ext_04_res = ext_04_analyze_per_100(
        annotated_candidates=annotated,
        ext_11_res=ext_11_res,
        switch_bundle=switch_bundle,
    )
    ext_14_res = ext_14_analyze_uncertainty_bounds(
        annotated_candidates=annotated,
        request_ctx=request_ctx,
        switch_bundle=switch_bundle,
    )
    ext_06_res = ext_06_analyze_test_feasibility(
        request_ctx=request_ctx,
        unallocated_budget_usd=unallocated,
        active_limits=active_limits,
        evaluated_candidates=annotated,
        switch_bundle=switch_bundle,
    )
    ext_05_res = ext_05_build_proposed_test(
        request_ctx=request_ctx,
        funded_placements=formatted_allocs,
        candidates=formatted_candidates,
        switch_bundle=switch_bundle,
        ext_06_result=ext_06_res,
    )

    comparisons: list[dict[str, Any]] = []
    creative_recs: list[dict[str, Any]] = []
    fallback_summaries: list[str] = []
    seen_ev_ids = {ref["source_id"] for ref in evidence_refs}
    for approval in approval_rows:
        aid, sid, decision = approval["ad_id"], approval["scope_id"], approval["decision"]
        if decision == "not_required":
            continue
        crop = approval["crop"]
        observation = approval["observation"]
        fallback_summaries.append(
            f"ELIG-11: {aid} in {sid} is {decision.replace('_', ' ')}"
            + (f" ({crop})" if crop else "") + "."
        )
        for source_id in approval["source_ids"]:
            if source_id not in seen_ev_ids:
                seen_ev_ids.add(source_id)
                evidence_refs.append({
                    "source_id": source_id,
                    "detail": f"ELIG-11 {aid} in {sid}: {decision}. {observation}",
                })
        if decision in {"approved", "approved_with_crop"}:
            creative_recs.append({
                "ad_variant_id": aid, "element": "placement creative",
                "proposed_change": f"Use the {crop} crop and retain the approved copy and CTA."
                if crop else "Retain the reviewed creative, copy and CTA for this placement.",
                "reference": observation.replace('"', "").replace("“", "").replace("”", ""),
                "source_id": aid,
            })
    for ab_item in ext_07_res:
        comparisons.append(ab_item["comparison"])
        fallback_summaries.append(ab_item["fallback_sentence"])
        for eid in ab_item["evidence_ids_used"]:
            if eid not in seen_ev_ids:
                seen_ev_ids.add(eid)
                evidence_refs.append({"source_id": eid, "detail": f"Completed comparison evidence ({ab_item['comparison_id']})."})
    if ext_05_res is not None:
        comparisons.append(ext_05_res["comparison"])
        fallback_summaries.append(ext_05_res["fallback_sentence"])
    if ext_06_res is not None:
        fallback_summaries.append(ext_06_res["fallback_sentence"])
    if ext_11_res is not None and ext_11_res["ext_11_triggered"]:
        if ext_11_res["creative_recommendation"] is not None:
            creative_recs.append(ext_11_res["creative_recommendation"])
        fallback_summaries.append(ext_11_res["fallback_sentence"])
        for eid in ext_11_res["evidence_ids_used"]:
            if eid not in seen_ev_ids:
                seen_ev_ids.add(eid)
                evidence_refs.append({"source_id": eid, "detail": "Video segment engagement evidence."})
    if ext_12_res is not None:
        fallback_summaries.append(ext_12_res["fallback_sentence"])
        for eid in ext_12_res["evidence_ids_used"]:
            if eid not in seen_ev_ids:
                seen_ev_ids.add(eid)
                evidence_refs.append({"source_id": eid, "detail": "Attribution / funnel caveat record."})
    if ext_08_res is not None:
        fallback_summaries.append(ext_08_res["fallback_sentence"])
        for eid in ext_08_res["evidence_ids_used"]:
            if eid not in seen_ev_ids:
                seen_ev_ids.add(eid)
                evidence_refs.append({"source_id": eid, "detail": "Peer/benchmark comparability record."})
    if ext_01_res is not None:
        fallback_summaries.append(ext_01_res["fallback_sentence"])
    if ext_02_res is not None:
        fallback_summaries.append(ext_02_res["fallback_sentence"])
    if ext_04_res is not None:
        fallback_summaries.append(ext_04_res["fallback_sentence"])
    if ext_14_res is not None:
        fallback_summaries.append(ext_14_res["fallback_sentence"])

    bundle_selection: Optional[dict[str, Any]] = None
    if switch_bundle["bundle_mode"]["enabled"]:
        selected_legs = [
            leg
            for c in annotated
            for leg in c.get("bundle_legs", [])
        ]
        if selected_legs:
            tot_n = sum(l["projected_sec_num"] for l in selected_legs)
            tot_d = sum(l["projected_sec_den"] for l in selected_legs)
            bundle_selection = {
                "selected_options": sorted({l["option_label"] for l in selected_legs}),
                "legs": [
                    {
                        "option_label": l["option_label"],
                        "scope_id": l["scope_id"],
                        "region": l["scope_region"],
                        "ad_variant_id": l["ad_id"],
                        "spend_usd": out_01_format_number(l["spend_usd"]),
                        "projected_outcomes": l["projected_outcomes"],
                        "projected_sec_num": l["projected_sec_num"],
                        "projected_sec_den": l["projected_sec_den"],
                    }
                    for l in selected_legs
                ],
                "total_spend_usd": out_01_format_number(sum((l["spend_usd"] for l in selected_legs), Fraction(0))),
                "total_projected_outcomes": sum(l["projected_outcomes"] for l in selected_legs),
                "combined_secondary_numerator": tot_n,
                "combined_secondary_denominator": tot_d,
                "combined_secondary_pct": out_01_format_number(Fraction(tot_n * 100, tot_d) if tot_d else None),
            }

    rules_fired = [
        "PREC-01",
        "VIS-01",
        "VIS-02",
        "VIS-03",
        "VIS-04",
        "VIS-05",
        "ELIG-01",
        "ELIG-02",
        "ELIG-03",
        "ELIG-04",
        "ELIG-05",
        "POOL-01",
        "MET-01",
        "MET-02",
        "MET-03",
        "MET-04",
        "ALLOC-01",
        "ALLOC-02",
        "ALLOC-03",
        "ALLOC-04",
        "ALLOC-05",
        "ALLOC-06",
        "ABST-01",
        "OUT-01",
        "OUT-02",
        "OUT-03",
    ]
    for cond_rid in (
        "ALLOC-07",
        "ALLOC-08",
        "EXT-03",
        "ELIG-08",
        "ELIG-09",
        "ELIG-10",
        "ELIG-11",
        "MET-07",
    ):
        if cond_rid in switch_bundle["rules_triggered"]:
            rules_fired.append(cond_rid)
    if switch_bundle["question_exclusions"]["enabled"]:
        rules_fired.append("EXT-09")

    stubs_used: list[str] = []
    trace_notes: list[str] = []
    if switch_bundle["placement_creative_approval"]["enabled"] and (phase2c is None or phase2c.dry_run):
        stubs_used.append("ELIG-11 stub")
        trace_notes.append("ELIG-11 stub: all creatives treated as approved.")

    block_disagreements = [
        c["block_price_disagreement"]
        for c in annotated
        if c.get("block_price_disagreement") is not None
    ]

    facts_bundle: dict[str, Any] = {
        "case_id": case_id,
        "request_summary": {
            "campaign_id": request_ctx["campaign_id"],
            "as_of": as_of,
            "decision_deadline": request_ctx["decision_deadline"],
            "budget_usd": out_01_format_number(request_ctx["budget_usd"]),
            "objective": request_ctx["objective"],
            "success_event": request_ctx["success_event"],
            "outcome_value_usd": out_01_format_number(request_ctx["outcome_value_usd"]),
            "incentive_cost_usd": out_01_format_number(request_ctx["incentive_cost_usd"]),
            "secondary_metric": request_ctx["secondary_metric"],
            "secondary_operator": request_ctx["secondary_operator"],
            "secondary_limit_pct": out_01_format_number(request_ctx["secondary_limit_pct"]),
        },
        "funded_placements": formatted_allocs,
        "unallocated_budget_usd": out_01_format_number(unallocated),
        "candidates": formatted_candidates,
        "closed_scopes": [s["scope_id"] for s in closed_scopes],
        "evidence_refs": evidence_refs,
        "rules_fired": rules_fired,
        "stubs_used": stubs_used,
        "phase2a_switches": {
            "block_mode": switch_bundle["block_mode"]["enabled"],
            "bundle_mode": switch_bundle["bundle_mode"]["enabled"],
            "projection_needed": switch_bundle["projection_needed"]["enabled"],
            "hidden_per_ad_values": switch_bundle["hidden_per_ad_values"]["enabled"],
            "question_exclusions": switch_bundle["question_exclusions"]["enabled"],
            "shared_ad_group_cap": switch_bundle["shared_ad_group_cap"]["enabled"],
            "min_confirmed_outcomes": switch_bundle["min_confirmed_outcomes"]["enabled"],
            "extra_secondary_cap": switch_bundle["extra_secondary_cap"]["enabled"],
            "elig_11_stub": bool(stubs_used),
        },
        "unsupported_rules": unsupported,
        "ambiguities": ambiguities,
        "ext_01_tolerance": ext_01_res,
        "ext_02_counterfactual": ext_02_res,
        "ext_04_per_100": ext_04_res,
        "ext_05_proposed_test": ext_05_res,
        "ext_06_test_feasibility": ext_06_res,
        "ext_07_completed_tests": ext_07_res,
        "ext_08_peer_benchmarks": ext_08_res,
        "ext_11_video": ext_11_res,
        "ext_12_attribution": ext_12_res,
        "ext_14_uncertainty_bounds": ext_14_res,
        "bundle_selection": bundle_selection,
        "comparisons": comparisons,
        "creative_recommendations": creative_recs,
        "elig11_approvals": approval_rows,
        "fallback_summaries": fallback_summaries,
    }

    retrieved_ids = {
        "scopes": sorted(s["scope_id"] for s in visible["scopes"]),
        "deliveries": sorted(d["delivery_id"] for d in visible["deliveries"]),
        "outcome_reports": sorted(
            o["report_id"] for rows in visible["outcomes_by_delivery"].values() for o in rows
        ),
        "secondary_reports": sorted(
            s["report_id"] for rows in visible["secondaries_by_delivery"].values() for s in rows
        ),
        "ad_limits": sorted(
            l["limit_id"] for rows in visible["ad_limits_by_scope_ad"].values() for l in rows
        ),
        "ab_tests": sorted(
            {a["comparison_id"] for rows in visible["ab_tests_by_delivery"].values() for a in rows}
        ),
        "video_segments": sorted(
            v["segment_report_id"] for rows in visible["videos_by_delivery"].values() for v in rows
        ),
    }

    trace_record: dict[str, Any] = {
        "case_id": case_id,
        "records_retrieved": retrieved_ids,
        "rules_fired": rules_fired,
        "rules_triggered": switch_bundle["rules_triggered"],
        "stubs_used": stubs_used,
        "notes": trace_notes,
        "block_price_disagreements": block_disagreements,
        "unknown_templates": sorted(set(unknown_templates)),
        "unsupported_rules": unsupported,
        "ambiguities": ambiguities,
        "tool_calls": [],
        "token_usage": {
            "model": None,
            "calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "cost_usd": 0.0,
        },
    }

    return facts_bundle, trace_record


def run_pipeline(
    requests_csv: str | Path,
    dataset_dir: str | Path,
    output_csv: str | Path | None = None,
    dump_bundle_path: str | Path | None = None,
    trace_jsonl_path: str | Path | None = None,
    detect_unsupported_only: bool = False,
    *,
    phase2c=None,
    case_ids: set[str] | None = None,
    max_cases: int | None = None,
) -> dict[str, Any]:
    """Execute Phase 1 pipeline across all rows in requests_csv."""
    requests = load_requests(requests_csv)
    if case_ids is not None:
        missing = case_ids - {req["case_id"] for req in requests}
        if missing:
            raise ValueError("Unknown case IDs: " + ", ".join(sorted(missing)))
        requests = [req for req in requests if req["case_id"] in case_ids]
    if max_cases is not None:
        if max_cases <= 0:
            raise ValueError("--max-cases must be positive")
        requests = requests[:max_cases]
    store = load_tables(dataset_dir)
    dry_run = phase2c is not None and phase2c.dry_run

    bundles: list[dict[str, Any]] = []
    traces: list[dict[str, Any]] = []
    output_rows: list[dict[str, Any]] = []
    unsupported_counts: Counter[str] = Counter()
    cases_with_unsupported = 0
    cases_with_ambiguities: list[tuple[str, list[str]]] = []

    for req in requests:
        bundle, trace = process_case(req, store, phase2c=phase2c)
        if phase2c is not None:
            phase2c.augment(req, bundle, trace, store)
        bundles.append(bundle)
        traces.append(trace)
        if bundle["unsupported_rules"]:
            cases_with_unsupported += 1
            for r in bundle["unsupported_rules"]:
                unsupported_counts[r] += 1
        if bundle["ambiguities"]:
            cases_with_ambiguities.append((bundle["case_id"], bundle["ambiguities"]))
        if not detect_unsupported_only and not dry_run and output_csv is not None:
            output_rows.append(out_01_format_row(bundle))

    if not detect_unsupported_only and not dry_run and output_csv is not None:
        write_output_csv(output_csv, output_rows)

    if dump_bundle_path is not None:
        p = Path(dump_bundle_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            for b in bundles:
                f.write(json.dumps(b, ensure_ascii=False) + "\n")

    if trace_jsonl_path is not None:
        p = Path(trace_jsonl_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            for t in traces:
                f.write(json.dumps(t, ensure_ascii=False) + "\n")

    return {
        "total_cases": len(requests),
        "cases_with_unsupported": cases_with_unsupported,
        "unsupported_counts": dict(sorted(unsupported_counts.items())),
        "cases_with_ambiguities": cases_with_ambiguities,
        "bundles": bundles,
        "phase2c": phase2c.finish(len(requests)) if phase2c is not None else None,
    }


def main(argv: list[str] | None = None) -> int:
    from agent.client import PHASES, write_usage_report
    from agent.pipeline import add_arguments, from_arguments

    parser = argparse.ArgumentParser(description="Marketing allocation engine with optional LLM creative review and writing.")
    parser.add_argument("--requests-csv", required=True, help="Path to requests CSV.")
    parser.add_argument("--output-csv", default=None, help="Path to write output CSV.")
    parser.add_argument("--dataset-dir", default="dataset", help="Path to dataset directory.")
    parser.add_argument("--dump-bundle", default=None, help="Optional path to dump facts bundles JSONL.")
    parser.add_argument("--trace-jsonl", default=None, help="Optional path to write trace JSONL.")
    parser.add_argument(
        "--detect-unsupported-only",
        action="store_true",
        help="Run detection only and print unsupported rule counts without writing output CSV.",
    )
    add_arguments(parser)
    args = parser.parse_args(argv)

    if not (args.detect_unsupported_only or args.dry_run or args.build_approvals or args.output_csv):
        parser.error("--output-csv is required for an allocation run")
    if args.llm and not args.dry_run and not args.output_csv:
        parser.error("--llm requires --output-csv for the generated allocations")
    if args.detect_unsupported_only and (args.llm or args.build_approvals):
        parser.error("--detect-unsupported-only cannot make model calls")
    if args.usage_report and args.dry_run:
        parser.error("--usage-report records actual usage. Dry-run estimates are printed separately.")
    selected = {case.strip() for names in args.case_ids for case in names.split(",") if case.strip()} if args.case_ids else None
    try:
        phase2c = from_arguments(args)
    except ValueError as exc:
        parser.error(str(exc))

    summary = run_pipeline(
        requests_csv=args.requests_csv,
        dataset_dir=args.dataset_dir,
        output_csv=args.output_csv,
        dump_bundle_path=args.dump_bundle,
        trace_jsonl_path=args.trace_jsonl,
        detect_unsupported_only=args.detect_unsupported_only,
        phase2c=phase2c,
        case_ids=selected,
        max_cases=args.max_cases,
    )
    if phase2c is None and args.usage_report is not None:
        empty_totals = {
            phase: {
                "calls": 0, "input_tokens": 0, "output_tokens": 0, "total_tokens": 0,
                "unknown_usage_calls": 0, "estimated_cost_usd": 0.0, "cache_hits": 0, "models": {},
            }
            for phase in PHASES
        }
        write_usage_report(args.usage_report, empty_totals, summary["total_cases"], "deterministic")
    print(
        json.dumps(
            {
                "total_cases": summary["total_cases"],
                "cases_with_unsupported": summary["cases_with_unsupported"],
                "unsupported_counts": summary["unsupported_counts"],
                "ambiguity_case_count": len(summary["cases_with_ambiguities"]),
                **({"phase2c": summary["phase2c"]} if summary["phase2c"] is not None else {}),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
