"""Provider calls with per-case token accounting and phase-specific JSONL traces."""

from __future__ import annotations

import json
import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter, sleep
from typing import Any, Callable
from uuid import uuid4

from .cache import ResponseCache, atomic_text, cache_key
from .config import LLMConfig

PHASES = ("approvals", "narrative")


class LLMError(RuntimeError):
    pass


class TokenCap(LLMError):
    pass


@dataclass(frozen=True)
class LLMResponse:
    text: str
    tools: list[dict]
    model: str
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None


def image_tokens(longest_side: int = 768, shortest_side: int = 768) -> int:
    """Approximate vision tiles. Actual billing varies by model and aspect ratio."""
    return 85 + 170 * math.ceil(longest_side / 512) * math.ceil(shortest_side / 512)


def prompt_tokens(value: Any, *, conservative: bool = False) -> int:
    if isinstance(value, str):
        if value.startswith("data:image/"):
            return image_tokens() * (2 if conservative else 1)
        size = len(value.encode("utf-8"))
        return size if conservative else math.ceil(size / 4)
    if isinstance(value, dict):
        return 4 + sum(prompt_tokens(k, conservative=conservative) + prompt_tokens(v, conservative=conservative)
                       for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return 4 + sum(prompt_tokens(item, conservative=conservative) for item in value)
    return 4


class LLMClient:
    def __init__(
        self, config: LLMConfig, cache: ResponseCache, trace_path: Path | None,
        transport: Callable[[dict], LLMResponse] | None = None,
    ):
        self.config = config
        self.cache = cache
        self.trace_path = trace_path
        self.run_id = uuid4().hex
        self.transport = transport or self._openai_request
        self.provider_client = None
        self.events: list[dict] = []
        self.case_tokens: dict[str, int] = defaultdict(int)

    def record(self, phase: str, case_id: str | None, event: str, **details) -> None:
        item = {
            "timestamp": datetime.now(timezone.utc).isoformat(), "run_id": self.run_id,
            "phase": phase, "case_id": case_id, "event": event, **details,
        }
        self.events.append(item)
        if self.trace_path is not None:
            self.trace_path.parent.mkdir(parents=True, exist_ok=True)
            with self.trace_path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n")

    def _openai_request(self, request: dict) -> LLMResponse:
        from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI, RateLimitError

        if self.provider_client is None:
            self.provider_client = OpenAI(api_key=self.config.api_key, base_url=self.config.base_url,
                                          timeout=60.0, max_retries=2)
        for attempt in range(5):
            try:
                result = self.provider_client.chat.completions.create(**request)
                break
            except (RateLimitError, APITimeoutError, APIConnectionError) as exc:
                if attempt == 4:
                    raise
                sleep(min(60, 10 * (attempt + 1)))
            except APIStatusError as exc:
                if exc.status_code not in {429, 500, 502, 503, 504} or attempt == 4:
                    raise
                sleep(min(60, 10 * (attempt + 1)))
        message = result.choices[0].message
        calls = [
            {"id": call.id, "name": call.function.name, "arguments": call.function.arguments}
            for call in (message.tool_calls or []) if call.type == "function"
        ]
        usage = result.usage
        return LLMResponse(
            message.content or "", calls, result.model or request["model"],
            usage.prompt_tokens if usage else None, usage.completion_tokens if usage else None,
            usage.total_tokens if usage else None,
        )

    def call(
        self, case_id: str, phase: str, purpose: str, messages: list[dict], *,
        tools: list[dict] | None = None, json_output: bool = False, output_limit: int = 700,
    ) -> LLMResponse:
        model = self.config.model_for(phase)
        if not model:
            raise LLMError(f"Configure the model for {phase}")
        request = {"model": model, "messages": messages, "temperature": 0,
                   "max_completion_tokens": output_limit}
        if tools:
            request.update(tools=tools, tool_choice="auto")
        if json_output:
            request["response_format"] = {"type": "json_object"}
        cost_bound = prompt_tokens(request, conservative=True) + output_limit + 128
        base = {"purpose": purpose, "model": model, "provider": self.config.provider,
                "input_tokens": 0, "output_tokens": 0, "total_tokens": 0,
                "estimated_cost_usd": 0.0, "latency_ms": 0, "tool_calls": [],
                "cached": False, "cap_exceeded": False}
        if self.case_tokens[case_id] + cost_bound > self.config.max_tokens_per_case:
            self.record(phase, case_id, "cap_stop", **(base | {"cap_exceeded": True, "reserved_tokens": cost_bound}))
            raise TokenCap("Per-case token budget cannot cover the next request")
        key = cache_key(self.config.base_url, request) if self.cache.enabled else None
        started = perf_counter()
        cached = self.cache.read(key) if key else None
        try:
            reply = LLMResponse(**cached) if cached is not None else self.transport(request)
        except Exception as exc:
            self.case_tokens[case_id] += cost_bound
            self.record(phase, case_id, "call_error", **(base | {
                "input_tokens": None, "output_tokens": None, "total_tokens": None,
                "estimated_cost_usd": None, "latency_ms": round((perf_counter() - started) * 1000),
                "error_type": type(exc).__name__,
            }))
            raise LLMError(f"Model request failed ({type(exc).__name__})") from None

        known = reply.input_tokens is not None and reply.output_tokens is not None
        used = reply.total_tokens
        if used is None and known:
            used = reply.input_tokens + reply.output_tokens
        self.case_tokens[case_id] += used if used is not None else cost_bound
        exceeded = self.case_tokens[case_id] >= self.config.max_tokens_per_case
        price = (self.config.cost(model, phase, reply.input_tokens, reply.output_tokens) if known else None)
        self.record(phase, case_id, "call", **(base | {
            "model": reply.model, "cached": cached is not None, "cap_exceeded": exceeded,
            "input_tokens": reply.input_tokens, "output_tokens": reply.output_tokens,
            "total_tokens": used, "estimated_cost_usd": 0.0 if cached else price,
            "latency_ms": round((perf_counter() - started) * 1000),
            "tool_calls": [{"name": call["name"], "status": "requested"} for call in reply.tools],
        }))
        if exceeded:
            raise TokenCap("Per-case model token cap reached")
        if key and cached is None and known:
            self.cache.write(key, reply.__dict__)
        return reply

    def totals(self, *, case_id: str | None = None) -> dict:
        result = {}
        for phase in PHASES:
            calls = [e for e in self.events if e["phase"] == phase and e["event"] in {"call", "call_error"}
                     and (case_id is None or e["case_id"] == case_id)]
            billed = [e for e in calls if not e["cached"]]
            per_model: dict[str, dict] = {}
            for provider, model in sorted({(e["provider"], e["model"]) for e in billed}):
                group = [e for e in billed if (e["provider"], e["model"]) == (provider, model)]
                per_model[model] = {"provider": provider, **_usage(group)}
            result[phase] = {**_usage(billed), "cache_hits": len(calls) - len(billed), "models": per_model}
        return result

    def finish(self, case_count: int, usage_report: Path | None = None) -> dict:
        totals = self.totals()
        for phase in PHASES:
            self.record(phase, None, "phase_totals", case_count=case_count, **totals[phase])
        if usage_report is not None:
            verifier_summary = _verifier_summary(self.events)
            write_usage_report(usage_report, totals, case_count, self.run_id, verifier_summary=verifier_summary)
        return totals


def _usage(calls: list[dict]) -> dict:
    costs = [e["estimated_cost_usd"] for e in calls]
    return {
        "calls": len(calls),
        "input_tokens": sum(e["input_tokens"] or 0 for e in calls),
        "output_tokens": sum(e["output_tokens"] or 0 for e in calls),
        "total_tokens": sum(e["total_tokens"] or 0 for e in calls),
        "unknown_usage_calls": sum(e["total_tokens"] is None for e in calls),
        "estimated_cost_usd": None if None in costs else round(sum(costs), 8),
    }


def _verifier_summary(events: list[dict]) -> dict[str, int]:
    return {
        "retries": sum(1 for e in events if e.get("event") == "verification_retry"),
        "fallbacks": sum(1 for e in events if e.get("event") == "fallback"),
        "cap_stops": sum(1 for e in events if e.get("event") == "cap_stop"),
    }


def summarize_trace_jsonl(trace_path: Path, usage_report: Path, case_count: int | None = None) -> dict:
    """Deterministically summarize an LLM JSONL trace into usage_report.md."""
    events = [
        json.loads(line)
        for line in trace_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    run_id = events[-1].get("run_id", "unknown") if events else "empty"
    if case_count is None:
        case_count = len({e.get("case_id") for e in events if e.get("case_id")})
    totals: dict[str, dict] = {}
    for phase in PHASES:
        calls = [e for e in events if e.get("phase") == phase and e.get("event") in {"call", "call_error"}]
        billed = [e for e in calls if not e.get("cached")]
        per_model: dict[str, dict] = {}
        for provider, model in sorted({(e.get("provider", "unknown"), e.get("model", "unknown")) for e in billed}):
            group = [e for e in billed if (e.get("provider", "unknown"), e.get("model", "unknown")) == (provider, model)]
            per_model[model] = {"provider": provider, **_usage(group)}
        totals[phase] = {**_usage(billed), "cache_hits": len(calls) - len(billed), "models": per_model}
    write_usage_report(usage_report, totals, case_count, run_id, verifier_summary=_verifier_summary(events))
    return totals


def write_usage_report(
    path: Path, totals: dict, case_count: int, run_id: str, *,
    verifier_summary: dict[str, int] | None = None,
) -> None:
    def usd(value):
        return "unavailable" if value is None else "$" + f"{value:.8f}"

    lines = ["# Model usage", "", f"Run {run_id} across {case_count} requests.", "",
             "| Phase | Provider | Model | API calls | Input | Output | Total | Estimated USD |",
             "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |"]
    for phase, summary in totals.items():
        for model, row in summary["models"].items():
            lines.append(f"| {phase} | {row['provider']} | {model} | {row['calls']} | {row['input_tokens']} | {row['output_tokens']} | {row['total_tokens']} | {usd(row['estimated_cost_usd'])} |")
        lines.append(f"| {phase} total | | | {summary['calls']} | {summary['input_tokens']} | {summary['output_tokens']} | {summary['total_tokens']} | {usd(summary['estimated_cost_usd'])} |")
    total_calls = sum(t["calls"] for t in totals.values())
    combined = sum(t["total_tokens"] for t in totals.values())
    costs = [t["estimated_cost_usd"] for t in totals.values()]
    total_cost = None if None in costs else sum(costs)
    divisor = case_count or 1
    vs = verifier_summary or {"retries": 0, "fallbacks": 0, "cap_stops": 0}
    lines += ["", f"Combined input tokens: {sum(t['input_tokens'] for t in totals.values())}.",
              f"Combined output tokens: {sum(t['output_tokens'] for t in totals.values())}.",
              f"Combined total tokens: {combined}. Average per request: {combined / divisor:.2f}.",
              f"Estimated total cost: {usd(total_cost)}. Estimated cost per request: {usd(total_cost / divisor if total_cost is not None else None)}.",
              f"Calls with unknown token usage: {sum(t['unknown_usage_calls'] for t in totals.values())}.",
              f"Cache hits: {sum(t['cache_hits'] for t in totals.values())}.",
              f"Verifier retries: {vs['retries']}. Verifier fallbacks: {vs['fallbacks']}. Token cap stops: {vs['cap_stops']}."]
    if total_calls == 0:
        lines.append(
            "Zero live API calls were recorded in this run (deterministic/cached/unconfigured mode; "
            "dry-run estimates are reported separately and excluded from actual usage)."
        )
    lines.append("")
    atomic_text(path, "\n".join(lines))
