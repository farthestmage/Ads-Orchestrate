"""Offline tests for Phase 2c LLM config, cache, token cap, ELIG-11 approvals, tools, writer, and verifier."""

from __future__ import annotations

import csv
import io
import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent.cache import ResponseCache, cache_key
from agent.client import LLMClient, LLMError, LLMResponse, TokenCap, summarize_trace_jsonl
from agent.config import GEMINI_ENDPOINT, LLMConfig
from agent.elig11 import Approval, ApprovalTable, Review
from agent.media import MediaError, Window, asset_paths, creative_media, duration_ms, played_windows, video_frame
from agent.pipeline import Phase2C
from agent.tools import CaseTools
from agent.verifier import Grounding, verify_numbers
from engine.loader import load_requests, load_tables, prec_01_request_context
from engine.main import main as cli_main, process_case, run_pipeline
from engine.visibility import vis_02_filter_tables


def _fake_jpeg() -> bytes:
    from PIL import Image

    img = Image.new("RGB", (64, 64), color=(180, 40, 40))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Step 1: Config, client, cache, tracing, token cap, and dry-run
# ---------------------------------------------------------------------------

def test_config_env_fallbacks_pricing_and_redaction(monkeypatch):
    for var in (
        "LLM_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "LLM_BASE_URL",
        "LLM_MODEL", "LLM_VISION_MODEL", "LLM_MAX_TOKENS_PER_CASE",
        "LLM_INPUT_COST_PER_1M", "LLM_OUTPUT_COST_PER_1M",
        "LLM_VISION_INPUT_COST_PER_1M", "LLM_VISION_OUTPUT_COST_PER_1M",
    ):
        monkeypatch.delenv(var, raising=False)

    # Empty env: works offline, no key or model
    cfg_empty = LLMConfig.from_env()
    assert cfg_empty.api_key is None
    assert cfg_empty.model is None
    assert cfg_empty.cost("unknown-model-x", "narrative", 1000, 500) is None

    # Live Phase2C requires key and model
    with pytest.raises(ValueError, match="LLM_API_KEY"):
        Phase2C(Path("dataset"), cfg_empty, llm=True)

    # Gemini fallback sets endpoint and redacts api_key in repr
    monkeypatch.setenv("GEMINI_API_KEY", "secret-gemini-key")
    monkeypatch.setenv("LLM_MODEL", "gemini-2.5-flash")
    monkeypatch.setenv("LLM_VISION_MODEL", "gemini-2.5-flash-lite")
    monkeypatch.setenv("LLM_VISION_INPUT_COST_PER_1M", "0.50")
    monkeypatch.setenv("LLM_VISION_OUTPUT_COST_PER_1M", "1.50")
    cfg_gem = LLMConfig.from_env(cap=12000)
    assert cfg_gem.api_key == "secret-gemini-key"
    assert cfg_gem.base_url == GEMINI_ENDPOINT
    assert cfg_gem.provider == "Google Gemini"
    assert cfg_gem.max_tokens_per_case == 12000
    assert "secret-gemini-key" not in repr(cfg_gem)
    assert cfg_gem.cost("gemini-2.5-flash-lite", "approvals", 1_000_000, 1_000_000) == pytest.approx(2.0)

    # Invalid cost / cap rejected
    monkeypatch.setenv("LLM_INPUT_COST_PER_1M", "-1")
    with pytest.raises(ValueError):
        LLMConfig.from_env()
    monkeypatch.delenv("LLM_INPUT_COST_PER_1M")
    with pytest.raises(ValueError):
        LLMConfig.from_env(cap=0)


def test_client_cache_trace_redaction_and_token_cap(tmp_path):
    cfg = LLMConfig(api_key="super-secret-token", model="gpt-4.1-mini", vision_model="gpt-4.1-mini", max_tokens_per_case=5000)
    trace_path = tmp_path / "llm_trace.jsonl"
    calls = []

    def transport(req: dict) -> LLMResponse:
        calls.append(req)
        return LLMResponse('{"ok":true}', [], "gpt-4.1-mini", 120, 30, 150)

    cache = ResponseCache(tmp_path / "cache", enabled=True)
    client = LLMClient(cfg, cache, trace_path, transport=transport)
    msgs = [{"role": "user", "content": [
        {"type": "text", "text": "hello"},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAASECRETBYTES"}},
    ]}]
    # Cache miss -> 1 transport call
    r1 = client.call("case_1", "narrative", "test_call", msgs, json_output=True)
    # Cache hit -> no new transport call, 0 cost
    r2 = client.call("case_1", "narrative", "test_call", msgs, json_output=True)
    assert len(calls) == 1
    assert r1.text == r2.text

    # No-cache bypasses reads and writes
    client_nc = LLMClient(cfg, ResponseCache(tmp_path / "cache", enabled=False), trace_path, transport=transport)
    client_nc.call("case_1", "narrative", "test_call", msgs, json_output=True)
    assert len(calls) == 2

    # Trace redaction: no API key and no base64 image payload
    trace_text = trace_path.read_text(encoding="utf-8")
    assert "super-secret-token" not in trace_text
    assert "AAAASECRETBYTES" not in trace_text
    events = [json.loads(line) for line in trace_text.splitlines()]
    assert any(e["cached"] is True and e["estimated_cost_usd"] == 0.0 for e in events if e["event"] == "call")

    # Token cap stops across multiple calls
    tight_cfg = LLMConfig(api_key="k", model="gpt-4.1-mini", max_tokens_per_case=400)
    tight_client = LLMClient(tight_cfg, ResponseCache(tmp_path / "c2", enabled=False), trace_path, transport=transport)
    with pytest.raises(TokenCap):
        tight_client.call("case_cap", "narrative", "first", [{"role": "user", "content": "hi"}], output_limit=300)
    assert any(e["event"] == "cap_stop" or e["cap_exceeded"] for e in tight_client.events)

    # Error response logs call_error and raises LLMError
    def failing_transport(_req: dict) -> LLMResponse:
        raise RuntimeError("boom")

    err_client = LLMClient(cfg, ResponseCache(tmp_path / "c3", enabled=False), trace_path, transport=failing_transport)
    with pytest.raises(LLMError):
        err_client.call("case_err", "narrative", "err", [{"role": "user", "content": "hi"}], output_limit=100)
    assert any(e["event"] == "call_error" for e in err_client.events)

    # Usage report & trace summarizer
    report_path = tmp_path / "usage.md"
    client.finish(case_count=2, usage_report=report_path)
    md = report_path.read_text(encoding="utf-8")
    assert "gpt-4.1-mini" in md and "Cache hits: 1." in md
    summarized = summarize_trace_jsonl(trace_path, tmp_path / "usage_from_trace.md", case_count=2)
    assert summarized["narrative"]["calls"] >= 2


def test_dry_run_makes_zero_network_calls_and_does_not_overwrite_output(tmp_path):
    sentinel = tmp_path / "output.csv"
    sentinel.write_text("do-not-overwrite\n", encoding="utf-8")
    llm_trace = tmp_path / "dry.jsonl"
    rc = cli_main([
        "--requests-csv", "dataset/sample_marketing_requests.csv",
        "--dataset-dir", "dataset",
        "--output-csv", str(sentinel),
        "--dry-run",
        "--llm-trace-jsonl", str(llm_trace),
    ])
    assert rc == 0
    assert sentinel.read_text(encoding="utf-8") == "do-not-overwrite\n"
    events = [json.loads(line) for line in llm_trace.read_text(encoding="utf-8").splitlines()]
    assert any(e["event"] == "dry_run_totals" for e in events)
    assert not any(e["event"] == "call" for e in events)


def test_zero_call_usage_report_explains_zero_calls(tmp_path):
    report_path = tmp_path / "zero_usage.md"
    rc = cli_main([
        "--requests-csv", "dataset/sample_marketing_requests.csv",
        "--dataset-dir", "dataset",
        "--output-csv", str(tmp_path / "out.csv"),
        "--max-cases", "2",
        "--usage-report", str(report_path),
    ])
    assert rc == 0
    txt = report_path.read_text(encoding="utf-8")
    assert "Zero live API calls were recorded" in txt
    assert "Verifier retries: 0. Verifier fallbacks: 0." in txt


# ---------------------------------------------------------------------------
# Step 2: ELIG-11 media review, crop, video segments, and approval gate
# ---------------------------------------------------------------------------

def test_elig11_approval_decisions_crops_unaffected_and_csv_persistence(tmp_path):
    store = load_tables("dataset")
    reqs = {r["case_id"]: r for r in load_requests("dataset/marketing_requests.csv")}

    # 1. Missing approvals CSV fails closed on required placements (never defaults to approved)
    missing_csv = tmp_path / "missing_approvals.csv"
    p2c_missing = Phase2C(Path("dataset"), LLMConfig(model="gpt-4.1-mini", vision_model="gpt-4.1-mini"),
                          approvals_path=missing_csv, no_cache=True)
    b638_miss, t638_miss = process_case(reqs["case_638"], store, phase2c=p2c_missing)
    assert b638_miss["funded_placements"] == []
    assert all(c["unfunded_reason"] == "elig11_missing_review" for c in b638_miss["candidates"])
    assert "ELIG-11 stub" not in t638_miss["stubs_used"]

    # 2. Unaffected placement (case_138 ad_23) is marked not_required internally and NOT blocked
    b138_miss, t138_miss = process_case(reqs["case_138"], store, phase2c=p2c_missing)
    by_ad_138 = {(r["ad_id"], r["scope_id"]): r for r in b138_miss["elig11_approvals"]}
    assert by_ad_138[("ad_21", "scope_295")]["decision"] == "missing"
    assert by_ad_138[("ad_23", "scope_295")]["decision"] == "not_required"
    assert by_ad_138[("ad_23", "scope_295")]["required"] is False
    # ad_23 in scope_295/296 remains qualified and funded even though ad_21 is missing review
    assert any(a["ad_variant_id"] == "ad_23" for a in b138_miss["funded_placements"])

    # 3. Audit row with decision="not_required" in CSV cannot satisfy a required review
    audit_csv = tmp_path / "audit_approvals.csv"
    with audit_csv.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["case_id", "ad_id", "scope_id", "decision", "crop", "observation", "source_model"])
        w.writerow(["case_638", "ad_188", "scope_1453", "not_required", "", "Audit row", ""])
        w.writerow(["case_638", "ad_71", "scope_1453", "approved_with_crop", "top 50% of height", "Wrong crop", "m"])
    p2c_audit = Phase2C(Path("dataset"), LLMConfig(model="gpt-4.1-mini", vision_model="gpt-4.1-mini"),
                        approvals_path=audit_csv, no_cache=True)
    b638_aud, _ = process_case(reqs["case_638"], store, phase2c=p2c_audit)
    reasons_aud = {c["ad_variant_id"]: c["unfunded_reason"] for c in b638_aud["candidates"]}
    assert reasons_aud["ad_188"] == "elig11_missing_review"  # not_required row rejected for required placement
    assert reasons_aud["ad_71"] == "elig11_unverified"  # wrong crop 50% != 76% rejected

    # 4. Build approvals via mocked vision transport: exact crop passes, locked-crop fails, unverified writes explicitly
    calls = []

    def vision_transport(req: dict) -> LLMResponse:
        calls.append(req)
        user_txt = req["messages"][1]["content"][0]["text"]
        payload = json.loads(user_txt)
        cid, aid = payload["case_id"], payload["ad_id"]
        if cid == "case_638" and aid == "ad_188":
            return LLMResponse(json.dumps({
                "decision": "approved_with_crop",
                "observation": "Top 76% crop keeps the Panchvati storefront and removes the other address.",
                "reviewed_window_ids": [],
            }), [], "vision-mock", 200, 40, 240)
        if cid == "case_638" and aid == "ad_71":
            return LLMResponse(json.dumps({
                "decision": "not_approved",
                "observation": "Rejected in test fixture.",
                "reviewed_window_ids": [],
            }), [], "vision-mock", 200, 40, 240)
        if cid == "case_639" and aid == "ad_188":
            # Production is locked: returning approved_with_crop must fail validation -> unverified!
            return LLMResponse(json.dumps({
                "decision": "approved_with_crop",
                "observation": "Invalid crop attempt on locked asset.",
                "reviewed_window_ids": [],
            }), [], "vision-mock", 200, 40, 240)
        return LLMResponse(json.dumps({
            "decision": "approved",
            "observation": "Compliant storefront creative.",
            "reviewed_window_ids": [],
        }), [], "vision-mock", 200, 40, 240)

    built_csv = tmp_path / "built_approvals.csv"
    res = run_pipeline(
        "dataset/marketing_requests.csv", "dataset",
        output_csv=tmp_path / "out_elig11.csv",
        case_ids={"case_638", "case_639"},
        phase2c=Phase2C(
            Path("dataset"),
            LLMConfig(api_key="k", model="vision-mock", vision_model="vision-mock"),
            build=True, approvals_path=built_csv, no_cache=True, transport=vision_transport,
        ),
    )
    assert res["total_cases"] == 2
    assert len(calls) == 4
    # Verify CSV contains explicit "unverified" (never blank) for case_639 ad_188
    rows_csv = {(r["case_id"], r["ad_id"], r["scope_id"]): r for r in csv.DictReader(built_csv.open(encoding="utf-8"))}
    assert rows_csv[("case_638", "ad_188", "scope_1453")]["decision"] == "approved_with_crop"
    assert rows_csv[("case_638", "ad_188", "scope_1453")]["crop"] == "top 76% of height"
    assert rows_csv[("case_638", "ad_71", "scope_1453")]["decision"] == "not_approved"
    assert rows_csv[("case_639", "ad_188", "scope_1455")]["decision"] == "unverified"
    # Verify case_638 funded ad_188, and case_639 blocked unverified ad_188
    b638_built = {b["case_id"]: b for b in res["bundles"]}["case_638"]
    b639_built = {b["case_id"]: b for b in res["bundles"]}["case_639"]
    assert [a["ad_variant_id"] for a in b638_built["funded_placements"]] == ["ad_188"]
    assert any(r["source_id"] == "ad_188" for r in b638_built["creative_recommendations"])
    c639_reasons = {c["ad_variant_id"]: c["unfunded_reason"] for c in b639_built["candidates"]}
    assert c639_reasons["ad_188"] == "elig11_unverified"


def test_media_carousel_video_windows_post_cutoff_and_missing_ffmpeg(monkeypatch, tmp_path):
    store = load_tables("dataset")
    reqs = {r["case_id"]: r for r in load_requests("dataset/marketing_requests.csv")}

    # Carousel path splitting preserves order and encodes full + crop preview
    paths_carousel = asset_paths(Path("dataset"), store.ads_by_id["ad_33"]["media_path"])
    assert len(paths_carousel) >= 2
    carousel_parts = creative_media(paths_carousel, [], crop_pct=76)
    texts = [p["text"] for p in carousel_parts if p["type"] == "text"]
    assert any("Image 1, full artwork" in t for t in texts)
    assert any("Image 2, approved top 76% preview" in t for t in texts)

    # Multi-delivery video windows ignore post-cutoff segments (vis_02) and merge overlapping windows
    windows = played_windows(
        [{"delivery_id": "d1"}, {"delivery_id": "d2"}],
        {
            "d1": [
                {"segment_report_id": "seg_1", "segment_start_ms": 0, "segment_end_ms": 2000},
                {"segment_report_id": "seg_2", "segment_start_ms": 1500, "segment_end_ms": 4000},
            ],
            "d2": [{"segment_report_id": "seg_3", "segment_start_ms": 1000, "segment_end_ms": 3000}],
        },
    )
    assert windows == [
        Window("d1", 0, 4000, ("seg_1", "seg_2")),
        Window("d2", 1000, 3000, ("seg_3",)),
    ]

    # Real video extraction on case_71 (if ffmpeg is available) and graceful unverified when missing
    r71 = reqs["case_71"]
    ctx71 = prec_01_request_context(r71)
    vis71 = vis_02_filter_tables(store, "case_71", ctx71["as_of"])
    ad200_paths = asset_paths(Path("dataset"), store.ads_by_id["ad_200"]["media_path"])
    vid_windows = played_windows(
        [d for d in vis71["deliveries"] if d["ad_id"] == "ad_200"],
        vis71["videos_by_delivery"],
    )
    assert vid_windows
    vid_parts = creative_media(ad200_paths, vid_windows, one_per_window=True)
    assert any(p["type"] == "image_url" for p in vid_parts)

    # Simulate missing ffmpeg on PATH -> inspect falls back to unverified
    duration_ms.cache_clear()
    video_frame.cache_clear()
    monkeypatch.setattr("agent.media.shutil.which", lambda _name: None)
    with pytest.raises(MediaError, match="Install ffmpeg"):
        creative_media(ad200_paths, vid_windows, one_per_window=True)
    duration_ms.cache_clear()
    video_frame.cache_clear()

    table = ApprovalTable(tmp_path / "v.csv")
    rev = Review(
        "case_71", "ad_200", "scope_1094", "Req", ("ad_200",), r71["as_of"],
        store.ads_by_id["ad_200"]["ad_copy"], store.ads_by_id["ad_200"]["cta"],
        store.ads_by_id["ad_200"]["media_path"], tuple(vid_windows), None,
    )
    client = LLMClient(LLMConfig(api_key="k", model="m", vision_model="m"),
                       ResponseCache(tmp_path / "vc", enabled=False), None,
                       transport=lambda _r: LLMResponse("{}", [], "m", 1, 1, 2))
    table.inspect(rev, Path("dataset"), client)
    assert table.lookup(rev).decision == "unverified"


# ---------------------------------------------------------------------------
# Step 3 & Step 4: Narrative gates, read-only tools, verifier, and evidence linking
# ---------------------------------------------------------------------------

def test_non_gated_case_makes_zero_calls_and_retains_template(tmp_path):
    store = load_tables("dataset")
    sreqs = {r["case_id"]: r for r in load_requests("dataset/sample_marketing_requests.csv")}
    # case_03 has no narrative gates (no EXT-05/07/08/10/11/12/13, no creative_recs, no ELIG-11)
    calls = []

    def fail_if_called(req: dict) -> LLMResponse:
        calls.append(req)
        raise AssertionError("Non-gated case should never call the model")

    p2c = Phase2C(
        Path("dataset"),
        LLMConfig(api_key="k", model="gpt-4.1-mini", vision_model="gpt-4.1-mini"),
        llm=True, no_cache=True, transport=fail_if_called,
    )
    out_det = tmp_path / "det.csv"
    out_llm = tmp_path / "llm.csv"
    run_pipeline("dataset/sample_marketing_requests.csv", "dataset", output_csv=out_det, case_ids={"case_03"})
    run_pipeline("dataset/sample_marketing_requests.csv", "dataset", output_csv=out_llm, case_ids={"case_03"}, phase2c=p2c)
    assert calls == []
    assert out_det.read_text(encoding="utf-8") == out_llm.read_text(encoding="utf-8")


def test_tools_enforce_case_and_as_of_scoping():
    store = load_tables("dataset")
    sreqs = {r["case_id"]: r for r in load_requests("dataset/sample_marketing_requests.csv")}
    bundle, _ = process_case(sreqs["case_01"], store)
    tools = CaseTools(Path("dataset"), sreqs["case_01"], bundle, store, {})

    assert "campaign_03" in tools.run("get_brief", {})[0]["brief"]
    with pytest.raises(ValueError, match="outside this case"):
        tools.run("inspect_creative", {"ad_id": "ad_999"})
    with pytest.raises(ValueError, match="outside this case"):
        tools.run("get_video_segments", {"delivery_id": "delivery_999"})
    with pytest.raises(ValueError, match="outside this case"):
        tools.run("get_ab_test", {"comparison_id": "ab-test_99"})
    with pytest.raises(ValueError, match="outside the recorded playback windows"):
        tools.run("inspect_creative", {"ad_id": "ad_13", "timestamp_sec": 999.0})

    # Inspect valid video creative succeeds and marks ad inspected
    info, imgs = tools.run("inspect_creative", {"ad_id": "ad_13", "timestamp_sec": 3.5})
    assert info["source_id"] == "ad_13"
    assert "ad_13" in tools.inspected_ads
    assert any(p["type"] == "image_url" for p in imgs)


def test_number_verifier_and_grounding_checks():
    # Date/timestamp normalization, IDs ignored, currency/percent distinguished
    assert verify_numbers("Evidence by May 10 on ad_999", ["cutoff 2026-05-10"]) == []
    assert verify_numbers("Window 0:04 to 00:07.800", ["00:04–00:07.8"]) == []
    assert verify_numbers("Spend $100", ["100%"]) == ["$100"]
    assert verify_numbers("2025-05-10", ["2026-05-10"]) == ["date2025-05-10"]

    store = load_tables("dataset")
    sreqs = {r["case_id"]: r for r in load_requests("dataset/sample_marketing_requests.csv")}
    bundle, _ = process_case(sreqs["case_01"], store)
    tools = CaseTools(Path("dataset"), sreqs["case_01"], bundle, store, {})
    g = Grounding(tools, sreqs["case_01"], bundle)

    # Unrelated candidate fact / bare number / uninspected visual claim all fail
    with pytest.raises(ValueError, match="Unsupported quantities"):
        g.claim({"text": "Spend $999 now", "source_ids": ["case_01"]})
    with pytest.raises(ValueError, match="outside its cited sources"):
        g.claim({"text": "Check ad_13", "source_ids": ["case_01"]})
    with pytest.raises(ValueError, match="Visual claims require a creative inspection"):
        g.claim({"text": "The video scene shows an offer.", "source_ids": ["ad_13"]})
    with pytest.raises(ValueError, match="outside the cited sources"):
        g.claim({"text": "Budget {{request_budget}}", "source_ids": ["ad_13"]})
    with pytest.raises(ValueError, match="outside the proposed test"):
        g.claim({"text": "Budget {{request_budget}}", "source_ids": ["case_01"]}, proposal=True)

    # After inspecting ad_13, video segment creative recommendation resolves to exact timestamp range
    tools.run("inspect_creative", {"ad_id": "ad_13", "timestamp_sec": 3.5})
    rec, refs = g.creative({
        "ad_variant_id": "ad_13", "element": "opening hook",
        "proposed_change": "Open with the product demo clip.",
        "reference": "00:03-00:04", "source_ids": ["video-segment_02"],
    }, allow_new=False)
    assert rec["source_id"] == "video-segment_02"
    assert rec["reference"] == "00:03–00:04"
    assert "video-segment_02" in refs


def test_gated_narrative_writer_retry_fallback_and_gates(tmp_path):
    store = load_tables("dataset")
    reqs = {r["case_id"]: r for r in load_requests("dataset/marketing_requests.csv")}
    sreqs = {r["case_id"]: r for r in load_requests("dataset/sample_marketing_requests.csv")}

    # Case 01 (overlapping gates: EXT-05, EXT-07, EXT-11, creative_recommendations):
    # Tool call -> bad response (unsupported number in rationale, invalid creative) -> retry repairs rationale, creative falls back
    step = {"n": 0}

    def writer_transport(req: dict) -> LLMResponse:
        step["n"] += 1
        if step["n"] == 1:
            return LLMResponse("", [
                {"id": "t1", "name": "inspect_creative", "arguments": json.dumps({"ad_id": "ad_13", "timestamp_sec": 3.5})},
            ], "gpt-4.1-mini", 400, 30, 430)
        if step["n"] == 2:
            return LLMResponse(json.dumps({
                "rationale": {"text": "Bad unsupported number 9999.", "source_ids": ["case_01"]},
                "comparisons_updates": [
                    {"comparison_id": "ab-test_01", "finding": {"text": "Result: {{comparison_1_finding}}", "source_ids": ["ab-test_01"]}},
                    {"comparison_id": None, "decision_rule": {"text": "Cap at {{guardrail}} within {{remaining_budget}}.", "source_ids": ["case_01"]}},
                ],
                "creative_recommendations": [
                    {"ad_variant_id": "ad_13", "element": "hook", "proposed_change": "Invalid 777%", "reference": "00:03-00:04", "source_ids": ["video-segment_02"]},
                ],
            }), [], "gpt-4.1-mini", 500, 120, 620)
        # Retry repairs rationale, leaves creative_0 broken to trigger per-field fallback
        return LLMResponse(json.dumps({
            "rationale": {"text": "Plan aligns with {{request_budget}} and {{guardrail}}.", "source_ids": ["case_01"]},
            "creative_recommendations": [
                {"ad_variant_id": "ad_13", "element": "hook", "proposed_change": "Still bad 888%", "reference": "00:03-00:04", "source_ids": ["video-segment_02"]},
            ],
        }), [], "gpt-4.1-mini", 450, 80, 530)

    out_csv = tmp_path / "gated.csv"
    trace_jsonl = tmp_path / "engine_trace.jsonl"
    llm_trace = tmp_path / "llm_trace.jsonl"
    p2c = Phase2C(
        Path("dataset"),
        LLMConfig(api_key="k", model="gpt-4.1-mini", vision_model="gpt-4.1-mini"),
        llm=True, no_cache=True, trace_path=llm_trace, transport=writer_transport,
    )
    res = run_pipeline(
        "dataset/sample_marketing_requests.csv", "dataset",
        output_csv=out_csv, trace_jsonl_path=trace_jsonl, case_ids={"case_01"}, phase2c=p2c,
    )
    b01 = res["bundles"][0]
    t01 = json.loads(trace_jsonl.read_text(encoding="utf-8").splitlines()[0])
    assert t01["verifier"]["retries"] == 1
    assert any(f["field"] == "creative_0" for f in t01["verifier"]["fallbacks"])
    assert "rationale" in t01["verifier"]["accepted"]
    assert "budget $180" in b01["llm_rationale"]
    # Allocations & metrics remain untouched
    assert b01["unallocated_budget_usd"] == 15

    # EXT-10 (language) and EXT-13 (new creative concept) integration test
    def ext13_transport(req: dict) -> LLMResponse:
        if "tools" in req:
            return LLMResponse("", [
                {"id": "t1", "name": "inspect_creative", "arguments": json.dumps({"ad_id": "ad_77"})},
            ], "gpt-4.1-mini", 300, 20, 320)
        return LLMResponse(json.dumps({
            "rationale": {"text": "New concept proposed under {{request_budget}}.", "source_ids": ["case_275"]},
            "creative_recommendations": [{
                "ad_variant_id": None,
                "element": "new video concept",
                "proposed_change": "Visual: show route payload check; headline: Fit your route; CTA: Learn More.",
                "reference": "Observed peer demo layout on ad_77",
                "source_ids": ["ad_77"],
            }],
        }), [], "gpt-4.1-mini", 350, 90, 440)

    p2c_ext13 = Phase2C(
        Path("dataset"),
        LLMConfig(api_key="k", model="gpt-4.1-mini", vision_model="gpt-4.1-mini"),
        llm=True, no_cache=True, transport=ext13_transport,
    )
    res_13 = run_pipeline(
        "dataset/marketing_requests.csv", "dataset",
        output_csv=tmp_path / "ext13.csv", case_ids={"case_275"}, phase2c=p2c_ext13,
    )
    b275 = res_13["bundles"][0]
    assert b275["unsupported_rules"] == []
    assert any(c["ad_variant_id"] is None and c["source_id"] == "ad_77" for c in b275["creative_recommendations"])

    # EXT-10 clears unsupported_rules when language alignment resolves (case_388)
    p2c_ext10 = Phase2C(
        Path("dataset"),
        LLMConfig(api_key="k", model="gpt-4.1-mini", vision_model="gpt-4.1-mini"),
        llm=True, no_cache=True,
        approvals_path=tmp_path / "ext10_app.csv",
        transport=lambda req: (
            LLMResponse("", [], "gpt-4.1-mini", 100, 10, 110)
            if "tools" in req else
            LLMResponse(json.dumps({
                "rationale": {"text": "Copy matches audience language under {{request_budget}}.", "source_ids": ["case_388"]},
            }), [], "gpt-4.1-mini", 120, 30, 150)
        ),
    )
    res_10 = run_pipeline(
        "dataset/marketing_requests.csv", "dataset",
        output_csv=tmp_path / "ext10.csv", case_ids={"case_388"}, phase2c=p2c_ext10,
    )
    assert res_10["bundles"][0]["unsupported_rules"] == []
    assert res_10["bundles"][0]["language_alignment"]

    # Gate level 'core' skips EXT-07/EXT-12-only cases (e.g., case_06 has EXT-12 only)
    core_calls = []
    p2c_core = Phase2C(
        Path("dataset"),
        LLMConfig(api_key="k", model="gpt-4.1-mini", vision_model="gpt-4.1-mini"),
        llm=True, gate_level="core", no_cache=True,
        transport=lambda req: core_calls.append(req) or LLMResponse("{}", [], "gpt-4.1-mini", 10, 10, 20),
    )
    run_pipeline(
        "dataset/sample_marketing_requests.csv", "dataset",
        output_csv=tmp_path / "core.csv", case_ids={"case_06"}, phase2c=p2c_core,
    )
    assert core_calls == []


def test_curated_25_case_end_to_end_with_evaluator(tmp_path):
    """Run a reproducible 25-case subset offline (mocked LLM + approval fixture) and verify with the evaluator."""
    from evaluator.loader import load_approvals_csv, load_dataset, load_output_csv
    from evaluator.main import evaluate_dataset

    curated_25 = {
        "case_36", "case_37", "case_38",
        "case_50", "case_88", "case_91", "case_138",
        "case_41", "case_58", "case_161",
        "case_72", "case_73",
        "case_388", "case_455",
        "case_71", "case_126", "case_249",
        "case_46", "case_47", "case_275",
        "case_52", "case_638", "case_639",
        "case_101", "case_237",
    }
    assert len(curated_25) == 25

    # Build deterministic approvals fixture covering all approval outcomes across the 25 cases:
    # approved, approved_with_crop, not_approved, unverified, plus unaffected ad_23 in case_138.
    approvals_csv = tmp_path / "curated_approvals.csv"
    fixture_rows = [
        ("case_52", "ad_167", "scope_191", "approved_with_crop", "top 76% of height", "Top 76% crop removes the other store address.", "vision-mock"),
        ("case_52", "ad_71", "scope_191", "not_approved", "", "Excluded in fixture to verify rejection gate.", "vision-mock"),
        ("case_71", "ad_200", "scope_1094", "approved", "", "Forward-facing outdoor running footage visible.", "vision-mock"),
        ("case_71", "ad_201", "scope_1094", "not_approved", "", "Side profile only.", "vision-mock"),
        ("case_101", "ad_101", "scope_1113", "approved", "", "Single cocoa-topped Da Hong Pao cup shown.", "vision-mock"),
        ("case_101", "ad_102", "scope_1113", "not_approved", "", "Matcha presentation outside booking.", "vision-mock"),
        ("case_126", "ad_198", "scope_1120", "approved", "", "Group-chat opening shown before build flow.", "vision-mock"),
        ("case_126", "ad_199", "scope_1120", "not_approved", "", "Missing group-chat opening.", "vision-mock"),
        ("case_138", "ad_21", "scope_295", "approved", "", "Existing booth cut remains approved.", "vision-mock"),
        ("case_237", "ad_21", "scope_1181", "approved", "", "Silent graphic cut shows Secret Santa search line.", "vision-mock"),
        ("case_237", "ad_23", "scope_1181", "not_approved", "", "Performer opening outside booking.", "vision-mock"),
        ("case_249", "ad_192", "scope_792", "approved", "", "Played window fits 4s slot with order-ahead message.", "vision-mock"),
        ("case_249", "ad_193", "scope_792", "not_approved", "", "Window exceeds 4s limit.", "vision-mock"),
        ("case_388", "ad_216", "scope_1273", "approved", "", "English body copy verified.", "vision-mock"),
        ("case_388", "ad_217", "scope_1273", "not_approved", "", "Non-English body copy.", "vision-mock"),
        ("case_455", "ad_216", "scope_1301", "not_approved", "", "English body copy in Telugu slot.", "vision-mock"),
        ("case_455", "ad_217", "scope_1301", "approved", "", "Telugu body copy verified.", "vision-mock"),
        ("case_638", "ad_188", "scope_1453", "approved_with_crop", "top 76% of height", "Top 76% crop hides other store address.", "vision-mock"),
        ("case_638", "ad_71", "scope_1453", "not_approved", "", "Rejected in fixture.", "vision-mock"),
        ("case_639", "ad_188", "scope_1455", "not_approved", "", "Full locked image shows another store address.", "vision-mock"),
        ("case_639", "ad_71", "scope_1455", "unverified", "", "Visual inspection inconclusive in fixture.", "vision-mock"),
    ]
    with approvals_csv.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["case_id", "ad_id", "scope_id", "decision", "crop", "observation", "source_model"])
        for row in fixture_rows:
            w.writerow(row)

    def curated_transport(req: dict) -> LLMResponse:
        first_content = req["messages"][1]["content"]
        first_raw = first_content if isinstance(first_content, str) else first_content[0]["text"]
        ctx = json.loads(first_raw)
        case_id = next(s for s in ctx["visible_source_ids"] if s.startswith("case_"))
        last_content = req["messages"][-1]["content"]
        last_raw = last_content if isinstance(last_content, str) else last_content[0]["text"]
        if '"instruction"' in last_raw and '"rejected"' in last_raw:
            # Retry path: repair rationale on case_50, leave case_88 unrepairable for fallback
            target = case_id if case_id == "case_50" else "case_wrong"
            return LLMResponse(json.dumps({
                "rationale": {"text": "Repaired rationale with {{request_budget}} and {{guardrail}}.", "source_ids": [target]},
            }), [], "gpt-4.1-mini", 200, 50, 250)
        if "tools" in req:
            # Call get_performance_summary on every gated case
            calls = [{"id": "t1", "name": "get_performance_summary", "arguments": "{}"}]
            if "EXT-13" in ctx["gates"]:
                calls.append({"id": "t2", "name": "inspect_creative", "arguments": json.dumps({"ad_id": "ad_77"})})
            return LLMResponse("", calls, "gpt-4.1-mini", 300, 30, 330)
        # Intentionally inject verifier failures on case_50 (repaired on retry) and case_88 (falls back)
        if case_id in {"case_50", "case_88"}:
            return LLMResponse(json.dumps({
                "rationale": {"text": "Unsupported bare number 99999.", "source_ids": [case_id]},
            }), [], "gpt-4.1-mini", 350, 60, 410)
        payload: dict = {
            "rationale": {"text": f"Verified plan for {case_id} under {{{{request_budget}}}} and {{{{guardrail}}}}.", "source_ids": [case_id]},
        }
        if "EXT-13" in ctx["gates"]:
            payload["creative_recommendations"] = [{
                "ad_variant_id": None,
                "element": "new video concept",
                "proposed_change": "Visual: show route payload check; headline: Fit your route; CTA: Learn More.",
                "reference": "Observed peer demo on ad_77",
                "source_ids": ["ad_77"],
            }]
        return LLMResponse(json.dumps(payload), [], "gpt-4.1-mini", 350, 80, 430)

    out_csv = tmp_path / "curated_25.csv"
    trace_jsonl = tmp_path / "curated_25_trace.jsonl"
    llm_trace = tmp_path / "curated_25_llm.jsonl"
    usage_md = tmp_path / "curated_25_usage.md"
    p2c = Phase2C(
        Path("dataset"),
        LLMConfig(api_key="k", model="gpt-4.1-mini", vision_model="gpt-4.1-mini"),
        llm=True, approvals_path=approvals_csv, no_cache=True,
        trace_path=llm_trace, usage_report=usage_md, transport=curated_transport,
    )
    res = run_pipeline(
        "dataset/marketing_requests.csv", "dataset",
        output_csv=out_csv, trace_jsonl_path=trace_jsonl, case_ids=curated_25, phase2c=p2c,
    )
    assert res["total_cases"] == 25
    assert res["cases_with_unsupported"] == 0

    # Check non-gated controls made zero LLM calls
    traces = {t["case_id"]: t for t in (json.loads(l) for l in trace_jsonl.read_text(encoding="utf-8").splitlines())}
    assert traces["case_36"]["token_usage"]["calls"] == 0
    assert traces["case_38"]["token_usage"]["calls"] == 0
    assert traces["case_50"]["verifier"]["retries"] == 1
    assert traces["case_50"]["verifier"]["fallbacks"] == []
    assert traces["case_88"]["verifier"]["retries"] == 1
    assert traces["case_88"]["verifier"]["fallbacks"]

    # Independent evaluator check across the 25-case subset
    sub_req_csv = tmp_path / "curated_25_reqs.csv"
    with Path("dataset/marketing_requests.csv").open(encoding="utf-8", newline="") as src, \
         sub_req_csv.open("w", encoding="utf-8", newline="") as dst:
        reader = csv.DictReader(src)
        writer = csv.DictWriter(dst, fieldnames=reader.fieldnames, lineterminator="\n")
        writer.writeheader()
        for row in reader:
            if row["case_id"] in curated_25:
                writer.writerow(row)

    eval_bundle = load_dataset(Path("dataset"), sub_req_csv)
    eval_out = load_output_csv(out_csv)
    eval_app = load_approvals_csv(approvals_csv)
    global_errors, evals = evaluate_dataset(eval_bundle, eval_out, max_stage=8, approvals_by_key=eval_app)
    assert global_errors == []
    fails = [e for e in evals if e.verdict == "FAIL"]
    assert fails == [], f"Unexpected FAILs: {[(e.case_id, e.summary_reason) for e in fails]}"
    # Only expected FLAGs: case_161 (R4 compatible definition wording) and case_639 (unfunded unverified candidate)
    flags = {e.case_id: e.issue_codes for e in evals if e.verdict == "FLAG"}
    assert flags == {"case_161": ["R4"], "case_639": ["ELIG-11"]}

