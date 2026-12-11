"""CLI entry point for the independent marketing-allocation evaluator."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "evaluation"

from .checks_decision import (
    check_d1_budget_reconciliation,
    check_d2_eligibility,
    check_d3_scope_pool_caps,
    check_d4_ad_limits,
    check_d5_question_constraints,
    check_d6_funded_metric_qualification,
    check_d7_optimality_and_ties,
    check_d8_empty_allocation_validity,
    check_elig11_creative_approval,
)
from .checks_evidence import (
    check_e1_source_resolution,
    check_e2_case_ownership,
    check_e3_cutoff_and_governing_versions,
    check_e4_required_citations,
)
from .checks_format import check_table_header_and_coverage, parse_case_row
from .checks_reasoning import (
    check_r1_decision_metrics,
    check_r2_text_number_tracing,
    check_r3_analyzed_comparisons,
    check_r4_pooling_compliance,
    check_r5_proposed_comparisons,
    check_r6_test_pricing_and_deadline,
    check_r7_creative_recommendations,
)
from .loader import DatasetBundle, OutputTable, load_approvals_csv, load_dataset, load_output_csv
from .models import CaseEvaluation, CheckResult
from .report import write_evaluation_markdown
from .switches import detect_case_switches
from .visibility import recompute_all_case_candidates


def evaluate_dataset(
    bundle: DatasetBundle,
    output_table: OutputTable,
    max_stage: int = 8,
    approvals_by_key: dict[tuple[str, str, str], dict[str, str]] | None = None,
) -> tuple[list[str], list[CaseEvaluation]]:
    """Run all checks up to max_stage across every requested case_id."""
    global_errors = check_table_header_and_coverage(output_table, bundle.request_order)
    evaluations: list[CaseEvaluation] = []

    for cid in bundle.request_order:
        ev = CaseEvaluation(case_id=cid)
        rows = output_table.rows_by_case_id.get(cid, [])
        if len(rows) != 1:
            msg = "Missing output row" if not rows else f"Duplicate output rows ({len(rows)})"
            ev.results.append(CheckResult(code="FMT", pillar="FMT", severity="FAIL", reason=msg))
            ev.steps.append("loaded case row (failed coverage)")
            evaluations.append(ev)
            continue

        row = rows[0]
        parsed, fmt_res = parse_case_row(row)
        ev.results.append(fmt_res)
        ev.steps.append("format & schema validated")

        if parsed is None:
            evaluations.append(ev)
            continue

        req = bundle.requests_by_id[cid]
        sw = detect_case_switches(bundle, req) if max_stage >= 3 else None

        if max_stage >= 2:
            ev.results.extend(
                [
                    check_d1_budget_reconciliation(req, parsed),
                    check_d2_eligibility(bundle, req, parsed),
                    check_d3_scope_pool_caps(bundle, parsed),
                    check_d4_ad_limits(bundle, req, parsed),
                ]
            )
            ev.steps.append(
                f"checked D1-D4 on {len(parsed['allocations_json'])} allocation(s)"
            )

        if max_stage >= 3:
            contrib_override = sw.per_ad_contributions if sw else None
            extra_sec_specs = sw.extra_secondary_caps if sw else None
            block_mode = sw.block_mode if sw else False
            candidates = recompute_all_case_candidates(
                bundle,
                req,
                per_ad_contribution_override=contrib_override,
                extra_secondary_specs=extra_sec_specs,
                block_mode=block_mode,
            )
            ev.results.append(
                check_r1_decision_metrics(
                    bundle, req, parsed, candidates, block_mode=block_mode, sw=sw
                )
            )
            ev.results.append(
                check_d6_funded_metric_qualification(
                    bundle, req, parsed, candidates, block_mode=block_mode, sw=sw
                )
            )
            ev.results.append(
                check_d8_empty_allocation_validity(
                    bundle, req, parsed, candidates, block_mode=block_mode, sw=sw,
                    approvals_by_key=approvals_by_key,
                )
            )
            ev.steps.append(
                f"recomputed {len(candidates)} candidate(s) (VIS-02..05/POOL-01) and checked R1, D6, D8"
            )
        else:
            candidates = {}

        if max_stage >= 4:
            ev.results.extend(
                [
                    check_e1_source_resolution(bundle, parsed),
                    check_e2_case_ownership(bundle, req, parsed),
                    check_e3_cutoff_and_governing_versions(bundle, req, parsed),
                    check_e4_required_citations(req, parsed, candidates),
                ]
            )
            ev.steps.append(
                f"verified {len(parsed['evidence_refs_json'])} cited record(s) (E1-E4)"
            )

        if max_stage >= 5 and sw is not None:
            ev.results.append(check_d5_question_constraints(bundle, req, parsed, candidates, sw))
            ev.results.append(
                check_elig11_creative_approval(
                    sw, bundle=bundle, req=req, parsed=parsed, approvals_by_key=approvals_by_key
                )
            )
            d7_res = check_d7_optimality_and_ties(
                bundle, req, parsed, candidates, sw, approvals_by_key=approvals_by_key
            )
            ev.results.append(d7_res)
            ev.steps.append(
                f"checked D5, ELIG-11, and compared against D7 LP/enumeration optimum"
            )

        if max_stage >= 6 and sw is not None:
            ev.results.extend(
                [
                    check_r2_text_number_tracing(bundle, req, parsed, candidates, sw),
                    check_r3_analyzed_comparisons(bundle, req, parsed),
                    check_r4_pooling_compliance(bundle, req, parsed),
                    check_r5_proposed_comparisons(req, parsed),
                    check_r6_test_pricing_and_deadline(bundle, req, parsed, sw),
                    check_r7_creative_recommendations(bundle, req, parsed, approvals_by_key=approvals_by_key),
                ]
            )
            ev.steps.append(
                "checked R2-R7 prose numbers, comparisons, pooling, test budget/deadline, and creative refs"
            )

        evaluations.append(ev)

    return global_errors, evaluations


def main(argv: list[str] | None = None) -> int:
    repo_root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description="Independent Orchestrate Evaluator")
    parser.add_argument(
        "--output-csv",
        type=Path,
        default=repo_root / "dataset" / "sample_output.csv",
        help="Path to output CSV to evaluate",
    )
    parser.add_argument(
        "--requests-csv",
        type=Path,
        default=repo_root / "dataset" / "sample_marketing_requests.csv",
        help="Path to matching requests CSV",
    )
    parser.add_argument(
        "--dataset-dir",
        type=Path,
        default=repo_root / "dataset",
        help="Path to raw dataset directory",
    )
    parser.add_argument(
        "--out-md",
        type=Path,
        default=repo_root / "runs" / "final" / "evaluation.md",
        help="Path to write evaluation.md report",
    )
    parser.add_argument(
        "--no-write-md",
        action="store_true",
        help="Skip writing evaluation.md",
    )
    parser.add_argument(
        "--approvals-csv",
        type=Path,
        default=None,
        help="Optional ELIG-11 approvals CSV to verify creative approval decisions",
    )
    parser.add_argument(
        "--stage",
        type=int,
        default=8,
        help="Run checks implemented up through stage N (1..8)",
    )
    parser.add_argument(
        "--run-planted-tests",
        action="store_true",
        help="Run Stage 7 planted-error suite on sample_output.csv",
    )
    args = parser.parse_args(argv)

    bundle = load_dataset(args.dataset_dir, args.requests_csv)
    output_table = load_output_csv(args.output_csv)
    approvals_by_key = load_approvals_csv(args.approvals_csv) if args.approvals_csv else None

    if args.run_planted_tests:
        from .planted_tests import run_planted_error_suite

        ok, lines = run_planted_error_suite(bundle, output_table)
        for line in lines:
            print(line)
        return 0 if ok else 1

    global_errors, evaluations = evaluate_dataset(
        bundle, output_table, max_stage=args.stage, approvals_by_key=approvals_by_key
    )

    if not args.no_write_md and args.stage >= 8:
        write_evaluation_markdown(
            out_path=args.out_md,
            evaluations=evaluations,
            output_csv_label=str(args.output_csv),
            requests_csv_label=str(args.requests_csv),
            global_errors=global_errors,
        )

    counts = {"PASS": 0, "FLAG": 0, "FAIL": 0}
    for ev in evaluations:
        counts[ev.verdict] += 1

    print(
        f"Stage {args.stage} | PASS: {counts['PASS']} | FLAG: {counts['FLAG']} | "
        f"FAIL: {counts['FAIL']} | Total: {len(evaluations)}"
    )
    if not args.no_write_md and args.stage >= 8:
        print(f"Wrote report: {args.out_md}")
    if global_errors:
        print("GLOBAL ERRORS:", global_errors)
    for ev in evaluations:
        if ev.verdict != "PASS":
            codes = ",".join(ev.issue_codes)
            print(f"  {ev.case_id} | {ev.verdict} | {codes} | {ev.summary_reason}")
    return 1 if (global_errors or counts["FAIL"] > 0) else 0


if __name__ == "__main__":
    sys.exit(main())
