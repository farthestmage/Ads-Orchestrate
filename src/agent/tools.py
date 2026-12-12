"""Case-scoped retrieval tools used by the narrative model."""

from __future__ import annotations

import json
import math
import re
from functools import lru_cache
from pathlib import Path

from engine.loader import DatasetStore
from engine.visibility import vis_02_filter_tables, vis_05_active_ad_limit

from .media import MediaError, asset_paths, creative_media, played_windows


def _tool(name: str, description: str, **params: str) -> dict:
    required = [key for key in params if key == "ad_id"]
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": {k: {"type": v} for k, v in params.items()},
                           "required": required, "additionalProperties": False}}}


TOOLS = [
    _tool("get_brief", "Read the case's campaign brief. The request governs the budget, metrics, and dates."),
    _tool("get_performance_summary", "Get the case's computed metrics, approved allocations and analyses."),
    _tool("inspect_creative", "Inspect this case's copy, CTA and stills or video frames. Supply delivery_id to select a played window.",
          ad_id="string", delivery_id="string", timestamp_sec="number"),
    _tool("get_video_segments", "Get timestamp bounds and already computed engagement for visible video segment records.", delivery_id="string"),
    _tool("get_ab_test", "Get visible design records and computed arm findings for this case.", comparison_id="string"),
]
_PARAMS = {schema["function"]["name"]: schema["function"]["parameters"]["properties"] for schema in TOOLS}


@lru_cache(maxsize=8)
def _briefs(root: Path) -> dict[str, str]:
    result = {}
    for path in sorted((root / "campaign_briefs").glob("*.md")):
        if not path.resolve().is_relative_to((root / "campaign_briefs").resolve()):
            continue
        contents = path.read_text(encoding="utf-8")
        match = re.search(r"Campaign ID\*\*\s+\x60(campaign_\d+)\x60", contents)
        if match:
            result[match[1]] = contents
    return result


class CaseTools:
    def __init__(self, dataset: Path, request: dict, facts: dict, store: DatasetStore, performance: dict):
        self.dataset, self.request, self.facts, self.store = dataset, request, facts, store
        self.performance = performance
        self.as_of, self.case_id = request["as_of"], request["case_id"]
        visible = vis_02_filter_tables(store, self.case_id, self.as_of)
        self.visible = visible
        self.deliveries = {d["delivery_id"]: d for d in visible["deliveries"]}
        for record in (facts.get("ext_08_peer_benchmarks") or {}).get("records", []):
            delivery = store.delivery_by_id.get(record.get("delivery_id"))
            if delivery and delivery["delivery_date"] <= self.as_of:
                self.deliveries[delivery["delivery_id"]] = delivery
        self.ads = {d["ad_id"]: store.ads_by_id[d["ad_id"]] for d in self.deliveries.values()}
        self.segments = {
            s["segment_report_id"]: s for d in self.deliveries.values()
            for s in store.video_by_delivery.get(d["delivery_id"], []) if s["reported_on"] <= self.as_of
        }
        self.sources = {ref["source_id"]: ref["detail"] for ref in facts["evidence_refs"]}
        self.sources.update({did: f"Visible delivery of {d['ad_id']} in {d['scope_id']}"
                             for did, d in self.deliveries.items()})
        self.sources.update({aid: f"Creative asset, copy and CTA for {aid}" for aid in self.ads})
        self.sources.update({sid: f"Video segment for {s['delivery_id']} at "
                                  f"{s['segment_start_ms']}–{s['segment_end_ms']} ms"
                             for sid, s in self.segments.items()})
        self.active_limits = {}
        for (sid, aid), limits in visible["ad_limits_by_scope_ad"].items():
            limit = vis_05_active_ad_limit(limits, self.as_of, [])
            if limit:
                self.active_limits[limit["limit_id"]] = (sid, aid)
                self.sources.setdefault(limit["limit_id"], f"Governing placement limit for {aid} in {sid}")
        self.inspected_ads: set[str] = set()

    def run(self, name: str, arguments: dict) -> tuple[dict, list[dict]]:
        schema = _PARAMS.get(name)
        if schema is None or not isinstance(arguments, dict) or set(arguments) - set(schema):
            raise ValueError("Tool name or arguments are invalid")
        for key, value in arguments.items():
            if schema[key]["type"] == "string" and (
                not isinstance(value, str) or len(value) > 60
            ):
                raise ValueError("Invalid identifier")
            if schema[key]["type"] == "number" and (
                type(value) not in (float, int) or not math.isfinite(value) or not 0 <= value <= 10_000
            ):
                raise ValueError("Invalid timestamp")
        if name == "inspect_creative":
            if "ad_id" not in arguments:
                raise ValueError("ad_id is required")
            return self.inspect_creative(**arguments)
        if name == "get_brief":
            campaign = self.request["campaign_id"]
            return {"campaign_id": campaign, "brief": _briefs(self.dataset.resolve()).get(campaign, ""),
                    "precedence": "The request governs all dates and allocation constraints."}, []
        if name == "get_performance_summary":
            return self.performance, []
        if name == "get_video_segments":
            did = arguments.get("delivery_id")
            if did is not None and did not in self.deliveries:
                raise ValueError("Delivery is outside this case")
            computed = {s["segment_report_id"]: s
                        for s in (self.facts.get("ext_11_video") or {}).get("segments", [])}
            return {"segments": [computed.get(sid, segment) for sid, segment in self.segments.items()
                                 if did is None or segment["delivery_id"] == did]}, []
        cid = arguments.get("comparison_id")
        selected = [row for rows in self.visible["ab_tests_by_delivery"].values() for row in rows
                    if cid is None or row["comparison_id"] == cid]
        if cid and not selected:
            raise ValueError("Comparison is outside this case or cutoff")
        arms = [item for item in self.facts["ext_07_completed_tests"] if cid is None or item["comparison_id"] == cid]
        return {"comparison_rows": selected, "computed": arms}, []

    def inspect_creative(self, ad_id: str, delivery_id: str | None = None,
                         timestamp_sec: float | None = None) -> tuple[dict, list[dict]]:
        if ad_id not in self.ads:
            raise ValueError("Ad is outside this case or cutoff")
        deliveries = [d for d in self.deliveries.values() if d["ad_id"] == ad_id
                      and (delivery_id is None or d["delivery_id"] == delivery_id)]
        if not deliveries:
            raise ValueError("Delivery is outside this ad's visible records")
        segs_by_delivery: dict[str, list[dict]] = {}
        for seg in self.segments.values():
            segs_by_delivery.setdefault(seg["delivery_id"], []).append(seg)
        windows = played_windows(deliveries, segs_by_delivery)
        when = round(timestamp_sec * 1000) if timestamp_sec is not None else None
        if when is not None:
            windows = [w for w in windows if w.start_ms <= when < w.end_ms]
            if not windows:
                raise ValueError("Timestamp falls outside the recorded playback windows")
        ad = self.ads[ad_id]
        paths = asset_paths(self.dataset, ad.get("media_path") or "")
        images = creative_media(paths, windows, at_ms=when, one_per_window=True)
        self.inspected_ads.add(ad_id)
        return {"ad_id": ad_id, "ad_copy": ad.get("ad_copy"), "cta": ad.get("cta"),
                "media_path": [p.relative_to(self.dataset.resolve()).as_posix() for p in paths],
                "delivery_ids": [d["delivery_id"] for d in deliveries],
                "segment_ids": [sid for w in windows for sid in w.source_ids],
                "source_id": ad_id}, images

    def trace_tool(self, name: str, arguments: dict, status: str) -> dict:
        safe_args = {
            key: val for key, val in arguments.items()
            if key in _PARAMS.get(name, {})
            and ((isinstance(val, str) and re.fullmatch(r"[a-z]+(?:-[a-z]+)?_\d+", val))
                 or (type(val) in (int, float) and math.isfinite(val)))
        }
        return {"name": name if name in _PARAMS else "unknown_tool", "arguments": safe_args, "status": status}
