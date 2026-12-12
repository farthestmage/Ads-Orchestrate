"""Optional Phase 2c workflow around the deterministic allocation engine."""

from __future__ import annotations

from argparse import ArgumentParser, Namespace
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from typing import Callable

from .cache import ResponseCache
from .client import LLMClient, LLMResponse
from .config import LLMConfig, REFERENCE_MODEL
from .elig11 import ApprovalTable
from .language import language_notes
from .writer import GATE_LEVELS, estimate_narrative, run_agent_writer, triggered_gates

_REPO_ROOT = Path(__file__).resolve().parents[2]


class Phase2C:
    def __init__(
        self, dataset: Path, config: LLMConfig, *, llm: bool = False, build: bool = False,
        dry_run: bool = False, gate_level: str = "full", approvals_path: Path | None = None,
        cache_path: Path | None = None, no_cache: bool = False, trace_path: Path | None = None,
        usage_report: Path | None = None, transport: Callable[[dict], LLMResponse] | None = None,
    ):
        if not dry_run and transport is None and (build or llm):
            if not config.api_key:
                raise ValueError("Live calls require LLM_API_KEY, OPENAI_API_KEY or GEMINI_API_KEY")
            if llm and not config.model:
                raise ValueError("Live narrative requires LLM_MODEL")
            if build and not config.model_for("approvals"):
                raise ValueError("Live approvals require LLM_VISION_MODEL or LLM_MODEL")
        self.dataset, self.config = dataset, config
        self.llm, self.build, self.dry_run = llm, build, dry_run
        self.gate_level, self.usage_report = gate_level, usage_report
        self.approvals = ApprovalTable(approvals_path or _REPO_ROOT / "runs" / "final" / "approvals.csv")
        self.client = LLMClient(config, ResponseCache(cache_path or _REPO_ROOT / ".llm_cache", not (no_cache or dry_run)),
                                trace_path, transport)
        self.gated_cases: Counter[str] = Counter()
        self.approval_results: Counter[str] = Counter()
        self.approvals_estimate: Counter = Counter()
        self.narrative_estimates: dict[str, Counter] = {level: Counter() for level in GATE_LEVELS}
        self.dry_trace = trace_path is not None

    def use_approvals(self, request: dict, candidates: list[dict], switches: dict, visible: dict) -> list[dict]:
        if not switches["placement_creative_approval"]["enabled"]:
            return []
        rows = []
        reviews = self.approvals.reviews(request, candidates, switches, visible)
        review_by_pair = {(review.ad_id, review.scope_id): review for review in reviews}
        if self.dry_run:
            for review in reviews:
                inputs, outputs = review.estimated_tokens()
                self.approvals_estimate.update(calls=1, input_tokens=inputs, output_tokens=outputs)
                if self.dry_trace:
                    model = self.config.model_for("approvals")
                    self.client.record("approvals", review.case_id, "dry_run_estimate", purpose="ELIG-11",
                                       model=model, input_tokens=inputs, output_tokens=outputs,
                                       estimated_cost_usd=self.config.cost(model, "approvals", inputs, outputs) if model else None,
                                       latency_ms=0, tool_calls=[], cached=False, cap_exceeded=False)
            return rows
        for candidate in candidates:
            aid, sid = candidate["ad_variant_id"], candidate["scope_id"]
            review = review_by_pair.get((aid, sid))
            if review is None:
                candidate["elig11_block_reason"] = None
                self.approval_results["not_required"] += 1
                rows.append({
                    "ad_id": aid, "scope_id": sid, "required": False,
                    "decision": "not_required", "crop": "",
                    "observation": "No placement creative requirement applies to this placement.",
                    "source_model": "", "source_ids": [aid], "asset_kind": "not_required",
                })
                continue
            if self.build:
                self.approvals.inspect(review, self.dataset, self.client)
            approval = self.approvals.lookup(review)
            candidate["elig11_block_reason"] = approval.reason()
            self.approval_results[approval.decision] += 1
            rows.append({
                "ad_id": review.ad_id, "scope_id": review.scope_id, "required": True, **asdict(approval),
                "source_ids": list(review.source_ids),
                "asset_kind": "video" if review.windows else ("asset" if review.media_path else "copy"),
            })
        return rows

    def augment(self, request: dict, bundle: dict, trace: dict, store) -> None:
        gates = triggered_gates(bundle, trace)
        self.gated_cases.update(gates)
        trace["llm_gates"] = sorted(gates & GATE_LEVELS[self.gate_level])
        if "EXT-10" in gates:
            notes = language_notes(bundle, store)
            bundle["language_alignment"] = notes
            for note in notes:
                bundle["fallback_summaries"].append(note["detail"])
                if note["ad_id"] not in {ref["source_id"] for ref in bundle["evidence_refs"]}:
                    bundle["evidence_refs"].append({"source_id": note["ad_id"], "detail": note["detail"]})
            if notes and all(note["match"] is not None for note in notes):
                for entry in (bundle, trace):
                    entry["unsupported_rules"] = [rule for rule in entry["unsupported_rules"] if rule != "EXT-10"]
        if self.dry_run:
            for level, allowed in GATE_LEVELS.items():
                enabled = gates & allowed
                if not enabled:
                    continue
                inputs, outputs = estimate_narrative(self.dataset, request, bundle, store, enabled)
                self.narrative_estimates[level].update(cases=1, calls=2, input_tokens=inputs, output_tokens=outputs)
                if self.dry_trace:
                    model = self.config.model_for("narrative")
                    self.client.record("narrative", request["case_id"], "dry_run_estimate", purpose="gated_narrative",
                                       gate_level=level, model=model, input_tokens=inputs, output_tokens=outputs,
                                       estimated_cost_usd=self.config.cost(model, "narrative", inputs, outputs) if model else None,
                                       latency_ms=0, tool_calls=[], cached=False, cap_exceeded=False)
        elif self.llm and trace["llm_gates"]:
            run_agent_writer(self.client, self.dataset, request, bundle, trace, store, set(trace["llm_gates"]))
            if any(item["ad_variant_id"] is None for item in bundle["creative_recommendations"]):
                for entry in (bundle, trace):
                    entry["unsupported_rules"] = [rule for rule in entry["unsupported_rules"] if rule != "EXT-13"]
            for comp in bundle["comparisons"]:
                if comp["status"] == "proposed" and comp["varied"] == ["llm_to_choose"]:
                    comp["varied"] = ["opening line"]
        if not self.dry_run:
            phases = self.client.totals(case_id=request["case_id"])
            billed = sum(phase["calls"] for phase in phases.values())
            all_costs = [phase["estimated_cost_usd"] for phase in phases.values()]
            models = sorted({name for phase in phases.values() for name in phase["models"]})
            trace["token_usage"] = {
                "model": models[0] if len(models) == 1 else None, "models": models, "calls": billed,
                "input_tokens": sum(p["input_tokens"] for p in phases.values()),
                "output_tokens": sum(p["output_tokens"] for p in phases.values()),
                "total_tokens": sum(p["total_tokens"] for p in phases.values()),
                "cost_usd": None if None in all_costs else sum(all_costs), "phases": phases,
            }
            trace["approval_decisions"] = bundle.get("elig11_approvals", [])

    def _priced_estimate(self, counts: Counter, phase: str) -> dict:
        input_tokens, output_tokens = counts["input_tokens"], counts["output_tokens"]
        model = self.config.model_for(phase)
        return {
            **dict(counts), "calls": counts["calls"], "input_tokens": input_tokens, "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens, "model": model,
            "estimated_cost_usd": self.config.cost(model, phase, input_tokens, output_tokens) if model else None,
            "reference_cost_usd": self.config.cost(REFERENCE_MODEL, phase, input_tokens, output_tokens),
        }

    def finish(self, case_count: int) -> dict:
        result = {"gated_cases_by_trigger": dict(sorted(self.gated_cases.items()))}
        if self.dry_run:
            approvals = self._priced_estimate(self.approvals_estimate, "approvals")
            levels = {level: self._priced_estimate(counts, "narrative") for level, counts in self.narrative_estimates.items()}
            for estimate in levels.values():
                estimate.setdefault("cases", 0)
                estimate.setdefault("calls", 0)
                estimate["with_approvals_total_tokens"] = approvals["total_tokens"] + estimate["total_tokens"]
                estimate["with_approvals_reference_cost_usd"] = round(
                    approvals["reference_cost_usd"] + estimate["reference_cost_usd"], 8
                )
                if None not in (approvals["estimated_cost_usd"], estimate["estimated_cost_usd"]):
                    estimate["with_approvals_estimated_cost_usd"] = round(
                        approvals["estimated_cost_usd"] + estimate["estimated_cost_usd"], 8
                    )
            if self.dry_trace:
                self.client.record("approvals", None, "dry_run_totals", **approvals)
                for level, estimate in levels.items():
                    self.client.record("narrative", None, "dry_run_totals", gate_level=level, **estimate)
            result["dry_run"] = {
                "approvals": approvals, "narrative": levels, "reference_model": REFERENCE_MODEL,
                "note": "Estimates assume a fresh approval build and two narrative calls per gated case. Actual usage varies with media, tools, retries and the provider.",
            }
        else:
            if self.build:
                self.approvals.save()
            result["approval_decisions"] = dict(self.approval_results)
            result["phase_usage"] = self.client.finish(case_count, self.usage_report)
        return result


def add_arguments(parser: ArgumentParser) -> None:
    parser.add_argument("--llm", action="store_true", help="Enable live narrative for gated cases")
    parser.add_argument("--build-approvals", action="store_true", help="Build ELIG-11 approvals for these requests")
    parser.add_argument("--approvals-csv", type=Path, help="Load or write a placement-approval CSV")
    parser.add_argument("--dry-run", action="store_true", help="Estimate approval and both narrative gate levels without API calls")
    parser.add_argument("--no-cache", action="store_true", help="Disable all LLM response cache reads and writes")
    parser.add_argument("--max-cases", type=int, help="Limit the number of requests processed")
    parser.add_argument("--case-ids", nargs="+", action="extend", help="Select case IDs, separated by spaces or commas")
    parser.add_argument("--max-tokens-per-case", type=int, help="Cap model tokens across the phases in this run")
    parser.add_argument("--gate-level", choices=tuple(GATE_LEVELS), default="full")
    parser.add_argument("--llm-trace-jsonl", type=Path, help="Append LLM events and phase totals here")
    parser.add_argument("--usage-report", type=Path, help="Write a Markdown report for this run's actual API usage")


def from_arguments(args: Namespace) -> Phase2C | None:
    if not (args.llm or args.build_approvals or args.dry_run or args.approvals_csv):
        return None
    trace = args.llm_trace_jsonl
    if trace is None and not args.dry_run and (args.llm or args.build_approvals):
        trace = _REPO_ROOT / "runs" / "final" / "llm_trace.jsonl"
    return Phase2C(
        Path(args.dataset_dir), LLMConfig.from_env(args.max_tokens_per_case),
        llm=args.llm, build=args.build_approvals, dry_run=args.dry_run, gate_level=args.gate_level,
        approvals_path=args.approvals_csv, no_cache=args.no_cache, trace_path=trace, usage_report=args.usage_report,
    )
