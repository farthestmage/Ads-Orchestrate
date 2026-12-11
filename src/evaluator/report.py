"""Report writer producing evaluation/evaluation.md per SUBMISSION.md."""

from __future__ import annotations

from pathlib import Path

from .models import CaseEvaluation


def _clean_field(text: str) -> str:
    return " ".join(text.replace("|", "/").splitlines()).strip()


def format_evaluation_markdown(
    evaluations: list[CaseEvaluation],
    output_csv_label: str,
    requests_csv_label: str,
    global_errors: list[str] | None = None,
) -> str:
    """Format count summary, global errors (if any), and one line per case_id."""
    counts = {"PASS": 0, "FLAG": 0, "FAIL": 0}
    for ev in evaluations:
        counts[ev.verdict] += 1

    lines: list[str] = [
        "# Evaluation Report",
        "",
        f"PASS: {counts['PASS']} | FLAG: {counts['FLAG']} | FAIL: {counts['FAIL']} | Total: {len(evaluations)}",
        f"Output CSV: `{output_csv_label}` | Requests CSV: `{requests_csv_label}`",
        "",
    ]
    if global_errors:
        lines.append(f"GLOBAL_ERRORS: {'; '.join(_clean_field(e) for e in global_errors)}")
        lines.append("")

    lines.append(
        "case_id | verdict | codes | reason | checks | steps"
    )
    for ev in evaluations:
        codes = ",".join(ev.issue_codes) if ev.issue_codes else "-"
        checks_run = (
            f"E{ev.pillar_symbol('E')} "
            f"R{ev.pillar_symbol('R')} "
            f"D{ev.pillar_symbol('D')}"
        )
        reason = _clean_field(ev.summary_reason)
        steps = _clean_field("; ".join(ev.steps)) if ev.steps else "-"
        lines.append(
            f"{ev.case_id} | {ev.verdict} | {codes} | {reason} | {checks_run} | steps: {steps}"
        )

    return "\n".join(lines) + "\n"


def write_evaluation_markdown(
    out_path: Path,
    evaluations: list[CaseEvaluation],
    output_csv_label: str,
    requests_csv_label: str,
    global_errors: list[str] | None = None,
) -> None:
    """Write UTF-8 LF evaluation.md report."""
    content = format_evaluation_markdown(
        evaluations=evaluations,
        output_csv_label=output_csv_label,
        requests_csv_label=requests_csv_label,
        global_errors=global_errors,
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(content, encoding="utf-8", newline="\n")
