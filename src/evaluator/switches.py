"""Request constraints independently extracted from the published dataset."""

from __future__ import annotations

import re
from calendar import month_abbr, month_name
from dataclasses import dataclass, field
from datetime import date
from fractions import Fraction

from .loader import DatasetBundle
from .visibility import get_governing_ad_limit, get_visible_deliveries


@dataclass
class BundleLeg:
    scope_id: str
    ad_id: str
    spend_usd: float
    projected_outcomes: int
    projected_sec_num: int | None = None
    projected_sec_den: int | None = None


@dataclass
class BundleOption:
    label: str
    legs: list[BundleLeg]
    overlaps_with: set[str] = field(default_factory=set)
    total_sec_num: int | None = None
    total_sec_den: int | None = None


@dataclass(frozen=True)
class TestSlot:
    label: str
    cost: Fraction
    needed: int
    available: int
    rate: Fraction
    start: date
    target: date
    lag: int | None


@dataclass
class DetectedSwitches:
    excluded_scopes: set[str] = field(default_factory=set)
    excluded_ads: set[str] = field(default_factory=set)
    min_confirmed_outcomes: int | None = None
    extra_secondary_caps: list[tuple[str, float, str, str | None]] = field(default_factory=list)
    shared_ad_group_caps: list[tuple[set[str], float]] = field(default_factory=list)
    block_mode: bool = False
    bundle_mode: bool = False
    bundle_options: list[BundleOption] = field(default_factory=list)
    per_ad_contributions: dict[str, tuple[float, bool]] = field(default_factory=dict)
    creative_approval_required: bool = False
    test_prices: dict = field(default_factory=dict)
    test_deadline: dict = field(default_factory=dict)
    test_slots: list[TestSlot] = field(default_factory=list)
    uncertain_cues: list[str] = field(default_factory=list)
    price_cue_uncertain: bool = False
    deadline_cue_uncertain: bool = False


_AMOUNT = r"(\d+(?:\.\d+)?)"
_ISO = r"\d{4}-\d{2}-\d{2}"
_MONTHS = {label.lower(): n for names in (month_abbr, month_name)
           for n, label in enumerate(names) if label}
_DATE = rf"(?:{_ISO}|(?:{'|'.join(_MONTHS)})\s+\d{{1,2}})"
_WORDS = dict(zip("one two three four five six seven eight nine ten".split(), range(1, 11)))
_CREATIVE_QUESTION = (
    r"placement approval requires|what exactly should we keep visible|"
    r"check the address visible in the asset|display only the top \d+%|production is locked|"
    r"which version is bookable.*on-screen wording|what visual cue must survive|"
    r"\b(?:keep|preserve)\b[^.!?]{0,60}\b(?:PDF|CTA)\b"
)
_CREATIVE_LIMIT = (
    r"signed trafficking handoff|same placement sign-off|only cleared render|"
    r"caption-only placement|artwork must (?:explicitly use|show)|show a working pickup-time choice|"
    r"keep a later .* frame|talent window.*keep both|existing booth cut remains approved|"
    r"must show (?:both|the exact)|needs the caption|accepts exactly one image|"
    r"single served|silent graphic cut|sound-off|mute autoplay"
)


def _match(pattern: str, text: str) -> str | None:
    result = re.search(pattern, text, re.I)
    return next((g for g in result.groups() if g is not None), None) if result else None


def _read_date(text: str, year: int) -> date:
    if "-" in text:
        return date.fromisoformat(text)
    month, day = text.lower().split()
    return date(year, _MONTHS[month], int(day))


def _parse_bundle(question: str, by_region: dict[str, str]) -> list[BundleOption]:
    if not by_region:
        return []
    region = "|".join(re.escape(x) for x in sorted(by_region, key=len, reverse=True))
    leg_pattern = (
        rf"\${_AMOUNT}\s+on\s+(?:({region})\s+)?(ad_\d+)(?:\s+in\s+({region}))?"
        r"\s+for\s+(\d+)(?:\s+qualifying\s+\w+)?"
        r"(?:\s+from\s+(\d+)\s+\w+\s+with\s+(\d+)\s+expected\s+\w+)?"
    )
    options = []
    for match in re.finditer(r"(?:^|\.\s+)([\w -]+):\s+spend\s+([^.]+(?:\.\d+[^.]*)*)", question, re.I):
        label, body = match.groups()
        legs = [
            BundleLeg(by_region[(pre or post).lower()], ad.lower(), float(spend), int(outcomes),
                      int(num) if num else None, int(den) if den else None)
            for spend, pre, ad, post, outcomes, den, num in re.findall(leg_pattern, body, re.I)
            if pre or post
        ]
        if not legs:
            continue
        if len(legs) > 1:
            projection = _match(r"^\.\s+The bundle projects ([^.]+)", question[match.end():]) or ""
            counts = {by_region[m.lower()]: (int(n), int(d)) for n, d, m in re.findall(
                rf"(\d+)\s+(?:\w+\s+)?from\s+(\d+)\s+({region})\s+\w+", projection, re.I
            )}
            for leg in legs:
                if leg.scope_id in counts:
                    leg.projected_sec_num, leg.projected_sec_den = counts[leg.scope_id]
        complete = all(leg.projected_sec_num is not None and leg.projected_sec_den is not None for leg in legs)
        options.append(BundleOption(
            label, legs,
            total_sec_num=sum(leg.projected_sec_num for leg in legs) if complete else None,
            total_sec_den=sum(leg.projected_sec_den for leg in legs) if complete else None,
        ))
    for i, opt in enumerate(options):
        pairs = {(leg.scope_id, leg.ad_id) for leg in opt.legs}
        for other in options[i + 1:]:
            if pairs & {(leg.scope_id, leg.ad_id) for leg in other.legs}:
                opt.overlaps_with.add(other.label)
                other.overlaps_with.add(opt.label)
    return options


def _parse_test(sw: DetectedSwitches, req: dict[str, str], reasons: list[str]) -> None:
    q = req["question"]
    as_of = date.fromisoformat(req["as_of"])
    target_text = _match(rf"\b(?:by\s+(?:the\s+)?|review is on\s+|if the\s+)({_DATE})\b", q)
    start_pattern = rf"\b(?:start(?:ing)?\s+(?:on\s+)?|slot\s+is\s+|clearance[^.]*?\bbegins\s+)({_DATE})\b"
    lag_pattern = r"\ballow\s+(\d+|\w+)\s+(?:more\s+)?days?\s+after\s+delivery|(?:reporting lag|review|settlement)\s+(?:is\s+|of\s+)?(\d+|\w+)\s+days?"
    needed_pattern = r"\b(?:needs?|needed|must book|slot takes)\s+(\d+)\b"
    available_pattern = r"\b(\d+)\s+(?:available|approved)\b[^,.]*?\bper arm\b"
    rate_pattern = r"\b(\d+(?:\.\d+)?)\s+(?:assigned\s+)?per arm\s+(?:per day|each day)"

    for reason in reasons:
        quotes = re.findall(rf"\b([A-Za-z][\w-]*)\s+costs\s+\${_AMOUNT}\s+total\b([^.]*)", reason, re.I)
        if not quotes:
            continue
        target = _read_date(target_text, as_of.year) if target_text else date.fromisoformat(req["decision_deadline"])
        start = _read_date(_match(start_pattern, reason) or req["as_of"], as_of.year)
        lag = _match(lag_pattern, reason)
        lag_days = (int(lag) if lag.isdigit() else _WORDS.get(lag.lower())) if lag else None
        for name, cost, desc in quotes:
            needed, available, rate = (_match(p, desc) for p in (needed_pattern, available_pattern, rate_pattern))
            if not (needed and available and rate and Fraction(rate) > 0):
                sw.test_slots.clear()
                sw.price_cue_uncertain = True
                return
            sw.test_slots.append(TestSlot(name, Fraction(cost), int(needed), int(available), Fraction(rate), start, target, lag_days))
        return

    sources = [q, *reasons]
    price_pattern = rf"\${_AMOUNT}[\s-]*(?:of\s+media\s+)?(?:for\s+each|per)[\s-]+arm\b"
    price = next((p for s in sources if (p := _match(price_pattern, s))), None)
    if price:
        fee_pattern = rf"one-time\s+\${_AMOUNT}\s+setup\s+fee|(?:setup|one-time fee)\s+(?:fee\s+)?is\s+\${_AMOUNT}"
        fee = next((f for s in sources if (f := _match(fee_pattern, s))), None)
        sw.test_prices = {"num_arms": 2, "arm_cost_usd": Fraction(price),
                          "one_time_fee_usd": Fraction(fee or "0")}
    elif re.search(r"current signed quote|signed test inventory|test prices", q, re.I):
        sw.price_cue_uncertain = True
    timing = "\n".join(sources)
    if target_text is None or not (sw.test_prices or _match(lag_pattern, timing)):
        return
    target = _read_date(target_text, as_of.year)
    start = _read_date(_match(start_pattern, timing) or req["as_of"], as_of.year)
    lag = _match(lag_pattern, timing)
    duration = _match(r"(\d+)\s+delivery\s+days?", timing)
    needed, available, rate = (_match(p, timing) for p in (needed_pattern, available_pattern, rate_pattern))
    if duration is None and (needed is None or rate is None or Fraction(rate) <= 0):
        sw.deadline_cue_uncertain = True
        return
    sw.test_deadline = {
        "target_date": target.isoformat(), "start_date": start.isoformat(),
        "delivery_days": int(duration) if duration else None,
        "reporting_lag_days": (int(lag) if lag.isdigit() else _WORDS.get(lag.lower())) if lag else None,
        "needed_per_arm": int(needed) if needed else None,
        "available_per_arm": int(available) if available else None,
        "daily_rate_per_arm": Fraction(rate) if rate else None,
    }


def detect_case_switches(bundle: DatasetBundle, req: dict[str, str]) -> DetectedSwitches:
    """Read only the case question and evidence visible at its cutoff."""
    sw = DetectedSwitches()
    q, as_of = req["question"], req["as_of"]
    by_region: dict[str, str] = {}
    reasons: list[str] = []
    ads: set[str] = set()
    for scope in bundle.scopes_by_case.get(req["case_id"], []):
        if scope["eligible"] != 1:
            continue
        sid, region = scope["scope_id"], scope.get("region")
        if region:
            by_region[region.lower()] = sid
            region = re.escape(region)
            if re.search(rf"\b{region}\s+(?:is closed|(?:dealer\s+)?(?:has stopped|is no longer) taking|has run out of)\b|\b(?:exclude|do not book)\s+{region}\b", q, re.I):
                sw.excluded_scopes.add(sid)
        for ad in sorted({d["ad_id"] for d in bundle.deliveries_by_scope.get(sid, [])}):
            if not get_visible_deliveries(bundle, sid, ad, as_of):
                continue
            ads.add(ad)
            limit = get_governing_ad_limit(bundle, sid, ad, as_of)
            if limit and limit.get("reason") and limit["reason"] not in reasons:
                reasons.append(limit["reason"])
    sw.excluded_ads.update(re.findall(r"\b(ad_\d+)\s+(?:is\s+)?(?:closed|excluded|paused|ineligible)\b", q, re.I))
    minimum = _match(r"at least (\d+) confirmed (?:qualifying )?outcomes?", q)
    if minimum:
        sw.min_confirmed_outcomes = int(minimum)
    for pct, qualifier in re.findall(rf"(?:also a|additional)\s+{_AMOUNT}%[^.]*?\b(?:cap|limit|ceiling|maximum)\b([^.]*)", q, re.I):
        level = "per_market" if re.search(r"every funded market|per market", qualifier, re.I) else "rollout"
        sw.extra_secondary_caps.append(("<=", float(pct), level, None))
    audit_floor = _match(rf"audited rate must be at least {_AMOUNT}%", q)
    if audit_floor:
        sw.extra_secondary_caps.append((">=", float(audit_floor), "audit", None))
    if re.search(r"require zero (?:live-mode )?misroutes?", q, re.I):
        sw.extra_secondary_caps.append(("<=", 0.0, "audit", "live_mode_misrouting_rate"))

    group = _match(r"shared cap covers ([^.]+?) together", q)
    versions = re.findall(rf"shared cap published and effective on ({_ISO}) (?:was|is) \${_AMOUNT}", q, re.I)
    if group or versions:
        members = set(re.findall(r"ad_\d+", group or ""))
        visible = [(day, amount) for day, amount in versions if day <= as_of]
        if members and members <= ads and visible:
            sw.shared_ad_group_caps.append((members, float(max(visible)[1])))
        else:
            sw.uncertain_cues.append("Shared ad-group cap could not be verified at the cutoff")

    sw.bundle_mode = bool(re.search(r"fixed booking options|cannot be prorated|overlaps both standalone", q, re.I))
    sw.block_mode = not sw.bundle_mode and bool(re.search(
        r"full-budget alternatives|at most one (?:complete )?block|no partial blocks|indivisible|one more \$?\d+ block",
        "\n".join([q, *reasons]), re.I,
    ))
    if sw.bundle_mode:
        sw.bundle_options = _parse_bundle(q, by_region)
        if not sw.bundle_options:
            sw.uncertain_cues.append("Fixed booking options could not be parsed")

    if req["objective"] == "net_value" and not req.get("outcome_value_usd", "").strip():
        dated = re.findall(rf"signed contribution terms published and effective on ({_ISO}) are ([^.]+(?:\.\d+[^.]*)*)", q, re.I)
        active = [(day, clause) for day, clause in dated if day <= as_of]
        if active:
            already_net = bool(re.search(r"already reflect returns and offer credits", q, re.I))
            for amount, ad in re.findall(rf"\${_AMOUNT}(?:\s+per\s+[\w ]+?)?\s+for\s+(ad_\d+)", max(active)[1], re.I):
                if ad in ads:
                    sw.per_ad_contributions[ad] = (float(amount), already_net)

    sw.creative_approval_required = bool(
        re.search(_CREATIVE_QUESTION, q, re.I) or any(re.search(_CREATIVE_LIMIT, reason, re.I) for reason in reasons)
    )
    _parse_test(sw, req, reasons)
    return sw
