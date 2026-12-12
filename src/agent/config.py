"""Environment configuration and reference API prices in USD per million tokens."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

GEMINI_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/openai/"
REFERENCE_MODEL = "gemini-2.5-flash-lite"
PRICES = {
    REFERENCE_MODEL: (Decimal("0.10"), Decimal("0.40")),
    "gemini-2.5-flash": (Decimal("0.30"), Decimal("2.50")),
    "gemini-3.5-flash-lite": (Decimal("0.30"), Decimal("2.50")),
    "gemini-3.1-flash-lite": (Decimal("0.25"), Decimal("1.50")),
    "gpt-4.1-mini": (Decimal("0.40"), Decimal("1.60")),
    "gpt-4.1-nano": (Decimal("0.10"), Decimal("0.40")),
    "gpt-4o-mini": (Decimal("0.15"), Decimal("0.60")),
}


def _rate(name: str) -> Decimal | None:
    value = os.getenv(name)
    if not value:
        return None
    try:
        rate = Decimal(value)
    except InvalidOperation:
        raise ValueError(f"{name} must be a non-negative USD rate") from None
    if not rate.is_finite() or rate < 0:
        raise ValueError(f"{name} must be a non-negative USD rate")
    return rate


@dataclass(frozen=True)
class LLMConfig:
    api_key: str | None = field(default=None, repr=False)
    base_url: str | None = field(default=None, repr=False)
    model: str | None = None
    vision_model: str | None = None
    max_tokens_per_case: int = 32_000
    input_rate: Decimal | None = None
    output_rate: Decimal | None = None
    vision_input_rate: Decimal | None = None
    vision_output_rate: Decimal | None = None

    @classmethod
    def from_env(cls, cap: int | None = None) -> LLMConfig:
        explicit = os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY")
        gemini = os.getenv("GEMINI_API_KEY")
        model = os.getenv("LLM_MODEL") or None
        vision = os.getenv("LLM_VISION_MODEL") or model
        endpoint = os.getenv("LLM_BASE_URL") or None
        if not endpoint and (not explicit and gemini or (model or vision or "").startswith("gemini-")):
            endpoint = GEMINI_ENDPOINT
        try:
            requested_cap = int(os.getenv("LLM_MAX_TOKENS_PER_CASE", "32000")) if cap is None else cap
        except ValueError:
            raise ValueError("LLM_MAX_TOKENS_PER_CASE must be a positive integer") from None
        if requested_cap <= 0:
            raise ValueError("Per-case token cap must be a positive integer")
        return cls(explicit or gemini, endpoint, model, vision, requested_cap,
                   _rate("LLM_INPUT_COST_PER_1M"), _rate("LLM_OUTPUT_COST_PER_1M"),
                   _rate("LLM_VISION_INPUT_COST_PER_1M"), _rate("LLM_VISION_OUTPUT_COST_PER_1M"))

    @property
    def provider(self) -> str:
        if self.base_url and "generativelanguage.googleapis.com" in self.base_url:
            return "Google Gemini"
        return "OpenAI-compatible" if self.base_url else "OpenAI"

    def model_for(self, phase: str) -> str | None:
        return (self.vision_model or self.model) if phase == "approvals" else self.model

    def cost(self, model: str, phase: str, inputs: int, outputs: int) -> float | None:
        default_in, default_out = PRICES.get(model, (None, None))
        in_rate, out_rate = self.input_rate, self.output_rate
        if phase == "approvals":
            in_rate = self.vision_input_rate if self.vision_input_rate is not None else in_rate
            out_rate = self.vision_output_rate if self.vision_output_rate is not None else out_rate
        in_rate = default_in if in_rate is None else in_rate
        out_rate = default_out if out_rate is None else out_rate
        if in_rate is None or out_rate is None:
            return None
        return float((inputs * in_rate + outputs * out_rate) / 1_000_000)
