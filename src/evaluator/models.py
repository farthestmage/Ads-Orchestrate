"""Data models for the independent evaluator."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Severity = Literal["PASS", "FLAG", "FAIL"]


@dataclass
class CheckResult:
    """Result of a single check (e.g. FMT, E1, R1, D1) for one case."""

    code: str
    pillar: Literal["FMT", "E", "R", "D"]
    severity: Severity
    reason: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class CaseEvaluation:
    """Aggregated evaluation result for one marketing request case_id."""

    case_id: str
    results: list[CheckResult] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)

    @property
    def verdict(self) -> Severity:
        if any(r.severity == "FAIL" for r in self.results):
            return "FAIL"
        if any(r.severity == "FLAG" for r in self.results):
            return "FLAG"
        return "PASS"

    @property
    def issue_codes(self) -> list[str]:
        return [r.code for r in self.results if r.severity in ("FAIL", "FLAG")]

    def pillar_symbol(self, pillar: Literal["E", "R", "D"]) -> str:
        pillar_results = [r for r in self.results if r.pillar == pillar]
        if not pillar_results:
            return "-"
        if any(r.severity == "FAIL" for r in pillar_results):
            return "✗"
        if any(r.severity == "FLAG" for r in pillar_results):
            return "⚑"
        return "✓"

    @property
    def summary_reason(self) -> str:
        fails = [r for r in self.results if r.severity == "FAIL"]
        if fails:
            return "; ".join(f"{r.code}: {r.reason}" for r in fails)
        flags = [r for r in self.results if r.severity == "FLAG"]
        if flags:
            return "; ".join(f"{r.code}: {r.reason}" for r in flags)
        return "All executed checks passed."
