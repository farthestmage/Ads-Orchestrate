"""Validate generated prose and bind its claims to visible case evidence."""

from __future__ import annotations

import re
from calendar import month_abbr, month_name
from decimal import Decimal
from typing import Iterable

_MONTHS = {label.lower(): n for names in (month_abbr, month_name) for n, label in enumerate(names) if label}
_ID = re.compile(r"\b(?:ad|scope|case|delivery|campaign|ab-test|arm|outcome-report|secondary-report|ad-limit|video-segment)_\d+\b")
_QUANTITY = re.compile(
    r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}:\d{2}(?:\.\d{1,3})?\b|"
    r"\b(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|"
    r"Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+\d{1,2}\b|"
    r"(?<![\w.])[\$€£]?\s*[+\-−]?\d+(?:,\d{3})*(?:\.\d+)?(?:\s*(?:%|percent(?:age points?)?))?(?![\w/])|"
    r"(?<!\w)\d+(?=/)|(?<=/)\d+(?!\w)",
    re.I,
)
_FACT = re.compile(r"\{\{([a-z][a-z0-9_]+)\}\}")
_QUOTE = re.compile(r'["“]([^"”]+)["”]')
_VISUAL = re.compile(r"\b(?:image|photo|still|frame|footage|video|carousel|scene|shows|visible|visual|on.screen)\b", re.I)


def _canonical_quantity(value: str) -> tuple[str, str | Decimal]:
    value = value.strip().lower().replace("−", "-")
    if ":" in value or re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) or value[0].isalpha():
        if ":" in value:
            minutes, seconds = value.split(":")
            return "timestamp", Decimal(minutes) * 60 + Decimal(seconds)
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return "date", value
        parts = value.split()
        if len(parts) == 2 and parts[0] in _MONTHS:
            return "month_day", f"{_MONTHS[parts[0]]:02d}-{int(parts[1]):02d}"
        return "date", value
    unit = value[0] if value[0] in "$€£" else ""
    if value.endswith("%") or "percent" in value:
        unit = "percentage_points" if "points" in value or "point" in value else "%"
    digits = re.search(r"[+\-]?\d+(?:,\d{3})*(?:\.\d+)?", value)[0]
    return unit, Decimal(digits.replace(",", ""))


def _quantities(text: str, *, expand_month_day: bool = False) -> set[tuple[str, str | Decimal]]:
    items = {_canonical_quantity(m[0]) for m in _QUANTITY.finditer(_ID.sub(" ", text))}
    if expand_month_day:
        items |= {("month_day", val[5:]) for kind, val in items if kind == "date" and isinstance(val, str) and len(val) == 10}
    return items


def verify_numbers(text: str, supported: Iterable[str]) -> list[str]:
    """Return ungrounded quantities, distinguishing counts, currency, percentages and dates."""
    known = set().union(*(_quantities(value, expand_month_day=True) for value in supported))
    missing = _quantities(text) - known
    return sorted(f"{unit}{value}" for unit, value in missing)


def _clean(value: object, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError("Requires concise text")
    return " ".join(value.split())


def timestamp_range(segment: dict) -> str:
    def stamp(ms: int) -> str:
        minutes, rem = divmod(ms, 60_000)
        seconds, millis = divmod(rem, 1000)
        fraction = f".{millis:03d}".rstrip("0") if millis else ""
        return f"{minutes:02}:{seconds:02}{fraction}"
    return stamp(segment["segment_start_ms"]) + "–" + stamp(segment["segment_end_ms"])


class Grounding:
    """Expose auditable facts and resolve their sources within the case."""

    def __init__(self, tools, request: dict, bundle: dict):
        self.tools = tools
        self.facts: dict[str, dict] = {}
        case = request["case_id"]
        req = bundle["request_summary"]
        dollar = "$"
        self.add("request_budget", f"budget {dollar}{req['budget_usd']}", [case])
        self.add("remaining_budget", f"unallocated rollout budget {dollar}{bundle['unallocated_budget_usd']}", [case])
        self.add("guardrail", f"{req['secondary_metric']} {req['secondary_operator']} {req['secondary_limit_pct']}%", [case])
        for i, candidate in enumerate(bundle["candidates"], 1):
            ad, scope = candidate["ad_variant_id"], candidate["scope_id"]
            source_ids = [ad, scope]
            deliveries = [d["delivery_id"] for d in tools.deliveries.values()
                          if (d["scope_id"], d["ad_id"]) == (scope, ad)]
            source_ids.extend(deliveries)
            for delivery_id in deliveries:
                for table in ("outcomes_by_delivery", "secondaries_by_delivery"):
                    source_ids.extend(
                        row["report_id"] for row in tools.visible[table].get(delivery_id, [])
                        if row["report_id"] in tools.sources
                    )
            label = f"{ad} in {scope}"
            self.add(f"candidate_{i}_allocated", f"{label}: {dollar}{candidate['allocated_usd']} allocated", source_ids)
            p, s = candidate["primary"], candidate["secondary"]
            if p["value"] is not None:
                unit = "$" if p["unit"] == "USD" else ""
                self.add(f"candidate_{i}_primary", f"{label}: {p['status']} {p['name']} {unit}{p['value']}", source_ids)
            if s["value"] is not None:
                self.add(f"candidate_{i}_secondary", f"{label}: {s['name']} {s['value']}%", source_ids)
        for index, comparison in enumerate(bundle["comparisons"], 1):
            cid = comparison["comparison_id"]
            if cid is not None:
                self.add(f"comparison_{index}_finding", comparison.get("finding", ""), [cid])
            else:
                for key in ("estimated_cost_usd", "available_for_test_usd"):
                    if comparison.get(key) is not None:
                        sources = [case, *((bundle.get("ext_05_proposed_test") or {}).get("evidence_ids_used") or [])]
                        label = key.replace("_usd", "").replace("_", " ")
                        self.add(f"proposal_{index}_{key}", f"{label} {dollar}{comparison[key]}", sources)

    def add(self, key: str, text: str, sources: list[str]) -> None:
        known = list(dict.fromkeys(source for source in sources if source in self.tools.sources))
        if text and known:
            self.facts[key] = {"text": text, "source_ids": known}

    def source_ids(self, value: object) -> list[str]:
        if not isinstance(value, list) or not 1 <= len(value) <= 8 or any(
            not isinstance(s, str) or s not in self.tools.sources for s in value
        ):
            raise ValueError("Requires known case source IDs")
        return list(dict.fromkeys(value))

    def claim(self, value: object, comparison_id: str | None = None, *, proposal: bool = False) -> tuple[str, list[str]]:
        if not isinstance(value, dict):
            raise ValueError("Requires an object containing text and source_ids")
        sources = self.source_ids(value.get("source_ids"))
        if comparison_id and comparison_id not in sources:
            raise ValueError("Claim must cite its comparison")
        text = _clean(value.get("text"), 470)
        plain = _FACT.sub("", text)
        numbers = verify_numbers(plain, [])
        if numbers:
            raise ValueError("Use fact placeholders. Unsupported quantities: " + ", ".join(numbers))
        if set(_ID.findall(plain)) - set(sources):
            raise ValueError("Claim mentions an identifier outside its cited sources")
        if _VISUAL.search(plain) and not self._inspected_sources(sources):
            raise ValueError("Visual claims require a creative inspection")
        expanded_sources = list(sources)

        def replace(match):
            fact = self.facts.get(match[1])
            if fact is None:
                raise ValueError("Unknown fact placeholder")
            if comparison_id and comparison_id not in fact["source_ids"]:
                raise ValueError("Fact belongs to a different comparison")
            if proposal and not match[1].startswith(("proposal_", "guardrail", "remaining_budget")):
                raise ValueError("Fact is outside the proposed test")
            if not set(sources).intersection(fact["source_ids"]):
                raise ValueError("Fact is outside the cited sources")
            expanded_sources.extend(fact["source_ids"])
            return fact["text"]

        rendered = _FACT.sub(replace, text)
        if "{" in rendered or "}" in rendered:
            raise ValueError("Unresolved fact placeholder")
        return rendered, list(dict.fromkeys(expanded_sources))

    def _inspected_sources(self, sources: list[str]) -> bool:
        return any(self.ad_for_source(s) in self.tools.inspected_ads for s in sources)

    def ad_for_source(self, source: str) -> str | None:
        if source in self.tools.ads:
            return source
        if source in self.tools.segments:
            source = self.tools.segments[source]["delivery_id"]
        if source in self.tools.deliveries:
            return self.tools.deliveries[source]["ad_id"]
        if source in self.tools.active_limits:
            return self.tools.active_limits[source][1]
        return None

    def creative(self, item: object, allow_new: bool) -> tuple[dict, list[str]]:
        if not isinstance(item, dict) or "ad_variant_id" not in item:
            raise ValueError("Requires a creative recommendation object")
        ad = item["ad_variant_id"]
        if ad is None and not allow_new or ad is not None and (not isinstance(ad, str) or ad not in self.tools.ads):
            raise ValueError("Creative ad ID is outside the case")
        if ad is not None and self.tools.ads[ad].get("ad_source") == "peer":
            raise ValueError("Creative recommendations require a client variant or a new concept")
        sources = self.source_ids(item.get("source_ids"))
        related = [source for source in sources if self.ad_for_source(source) == ad] if ad else [
            source for source in sources if self.ad_for_source(source)
        ]
        if not related:
            raise ValueError("No cited source resolves to the creative")
        element = _clean(item.get("element"), 140)
        proposed = _clean(item.get("proposed_change"), 450)
        reference = _clean(item.get("reference"), 320)
        source = next((sid for sid in related if sid in self.tools.segments), related[0])
        assets = [self.tools.ads[aid] for sid in related if (aid := self.ad_for_source(sid)) in self.tools.ads]
        support = [asset.get(field) or "" for asset in assets for field in ("ad_copy", "cta")]
        if source in self.tools.segments and ad is not None:
            if ad not in self.tools.inspected_ads:
                raise ValueError("Video claim requires a creative inspection")
            reference = timestamp_range(self.tools.segments[source])
            support.append(reference)
        else:
            quotations = _QUOTE.findall(reference)
            if quotations and not all(any(q in v for v in support) for q in quotations):
                raise ValueError("Creative quotation does not match the cited ad")
            if not quotations and reference not in support and not self._inspected_sources(related):
                raise ValueError("Image or qualitative reference requires a creative inspection")
        if ad is None and not self._inspected_sources(related):
            raise ValueError("New concepts need a cited creative inspection")
        ungrounded = verify_numbers(" ".join((element, proposed, reference)), support)
        if ungrounded:
            raise ValueError("Unsupported creative quantities: " + ", ".join(ungrounded))
        return {"ad_variant_id": ad, "element": element, "proposed_change": proposed,
                "reference": reference, "source_id": source}, sources

    def link(self, existing: list[dict], sources: Iterable[str]) -> list[dict]:
        result = list(existing)
        seen = {ref["source_id"] for ref in existing}
        for source in sources:
            if source not in seen:
                result.append({"source_id": source, "detail": self.tools.sources[source]})
                seen.add(source)
        return result
