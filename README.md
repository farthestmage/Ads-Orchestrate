# Campaign Allocation Agent

A modular marketing budget-allocation system across **30 client campaigns** and **500 decision requests**, combining a **deterministic optimization engine**, **bounded multimodal & tool-using LLM components**, and an **independent zero-engine-import evaluator**.

- **51 / 51** offline unit & integration tests passing (`pytest`)
- **10 / 10** planted-bug evaluator checks passing
- **139 / 139** live multimodal `ELIG-11` vision reviews (`gemini-2.5-flash`) with 0 API errors
- **497 PASS | 3 FLAG | 0 FAIL** across all 500 scored requests ([runs/final/evaluation.md](runs/final/evaluation.md))

---

## Repository Structure

```text
.
├── rules/                  # Authoritative domain specification & runtime template registries
│   ├── rulebook.md         # Formal rules: VIS-01..05, ELIG-01..11, MET-01..07, POOL-01, ALLOC-01..08, EXT-01..14
│   ├── case_switches.md    # Structured switch contract (SW-01..SW-18) & DB cross-check matrix
│   ├── ambiguities.md      # Documented rule/dataset edge cases
│   ├── elig11_cases.csv    # 70-case index of placement creative approval requirements
│   └── template_tables/    # Normalized CSV registries read at runtime by src/engine/templates.py
├── src/
│   ├── engine/             # Deterministic pipeline: cutoffs, pooling, exact Fraction math, LP/greedy allocation
│   ├── agent/              # LLM layer: ELIG-11 vision compliance, 5 read-only tools, narrative writer, verifier
│   └── evaluator/          # Independent auditor (imports zero modules from src/engine or src/agent)
├── dataset/                # 500 requests, 30 campaign briefs, 7 SQLite DBs, and creative media (images/videos)
├── runs/final/             # Generated 500-row output.csv, vision approvals.csv, traces, and evaluation reports
├── tests/                  # Offline unit, integration, and evaluator isolation tests
└── docs/                   # Problem specification and output JSON schema guide
```

---

## What Is a Request?

Each row in [`dataset/marketing_requests.csv`](dataset/marketing_requests.csv) is one budget decision snapshot for a single client campaign (`case_id`, `campaign_id`), containing:

- **Snapshot cutoff (`as_of`)** & **deadline (`decision_deadline`)**: strictly forbids using any delivery, outcome, limit, A/B test, or video segment reported after `as_of`.
- **Budget & objective**: `budget_usd`, `objective` (`cost_per_outcome`, `max_confirmed_outcomes`, or `net_value`), `success_event`, and optional unit economics (`outcome_value_usd`, `incentive_cost_usd`).
- **Secondary guardrail**: a protected metric constraint such as `invalid_campaign_code_rate <= 10%` or `seven_day_uninstall_rate <= 10%`.
- **Natural-language `question`**: states placement constraints (e.g., closed markets, shared ad-group caps, indivisible blocks, creative rules/crops) and analytical asks (completed A/B test review, follow-up test budget/deadline feasibility, or video opening recommendations).

From each request, the pipeline produces one row in `output.csv` with `allocations_json`, `unallocated_budget_usd`, `decision_metrics_json`, `creative_recommendations_json`, `comparisons_json`, `evidence_refs_json`, and `rationale`.

---

## How the Pipeline Works & Where the LLM Is Used

```mermaid
flowchart LR
    R["Request Row + as_of Cutoff"] --> V["1. Visibility Gates<br/>(VIS-01..05)"]
    V --> S["2. Scope & Pooling +<br/>CSV Switch Extraction"]
    S --> E{"3. ELIG-11<br/>Creative Rule?"}
    E -- Yes --> LLM1["Agent: Vision LLM<br/>(Copy, Crops, Video Frames)"]
    E -- No --> M["4. Exact Fraction Metrics &<br/>LP / Greedy / Bundle Allocation"]
    LLM1 -- "Fail-Closed Gate" --> M
    M --> X["5. Deterministic Extras<br/>(EXT-01..14)"]
    X --> G{"6. Narrative Gate<br/>& --llm enabled?"}
    G -- Yes --> LLM2["Agent: Read-Only Tools +<br/>Writer + Verifier"]
    G -- No --> O["7. Verified output.csv"]
    LLM2 --> O
    O --> EV["8. Zero-Import Evaluator<br/>(PASS / FLAG / FAIL)"]
```

### Why Use an LLM Inside a Deterministic Engine?

Arithmetic, date cutoffs, budget caps, and optimization should **never** be guessed by a language model. Python owns every quantitative and structural guarantee (`as_of` filtering, exact `Fraction` guardrail checks, greedy/LP/bundle optimization, and 100% deterministic template/switch extraction with `0` unknown templates across all 500 cases).

The LLM is strictly bounded to the **two tasks deterministic code cannot do**:

1. **Multimodal Placement Creative Review (`src/agent/elig11.py` — `ELIG-11`):**
   - When a request or active `ad_limits.reason` requires visual/copy compliance (e.g., *"only show the correct store address"* or *"display only the top 76% of the image"*), Python extracts the ad's copy, CTA, carousel images, deterministic `top N%` image crop preview, or `ffmpeg` frames from played `video_segment_metrics` windows (`reported_on <= as_of`).
   - A vision model (`gemini-2.5-flash`) inspects the media and returns a structured decision (`approved`, `approved_with_crop`, `not_approved`, or `unverified`).
   - **Fail-closed enforcement:** Python feeds that decision into `ALLOC-01`. If a required placement is `not_approved`, `unverified`, or `missing`, Python blocks funding—the LLM never chooses dollar amounts.

2. **Tool-Using Narrative & Creative Writer + Grounding Verifier (`src/agent/writer.py`, `tools.py`, `verifier.py`):**
   - Triggered only on analytical/creative-gated cases (`EXT-05`, `EXT-07`, `EXT-08`, `EXT-10`, `EXT-11`, `EXT-12`, `EXT-13`, `ELIG-11`).
   - **Step 1 (Tool Selection):** The model calls up to 4 of 5 read-only, `case_id`- and `as_of`-scoped tools (`get_brief`, `get_performance_summary`, `inspect_creative`, `get_video_segments`, `get_ab_test`) to inspect creatives or test context.
   - **Step 2 (Structured Generation + Verification):** The model outputs JSON prose using `{{fact_id}}` placeholders. `verifier.py` checks every number, currency, percentage, date, timestamp, and `source_id` against field-scoped deterministic facts—running one repair retry on mismatch and falling back per-field to verified templates if ungrounded. It cannot modify `allocations_json`, `unallocated_budget_usd`, or `decision_metrics_json`.

*(Note: The final scored [`runs/final/output.csv`](runs/final/output.csv) uses the 139 live `gemini-2.5-flash` `ELIG-11` vision approvals from [`runs/final/approvals.csv`](runs/final/approvals.csv) paired with verified deterministic templates, while `--llm` narrative mode is verified offline across the 25-case mocked suite in [`tests/test_phase2c.py`](tests/test_phase2c.py).)*

---

## Minimal Worked Example: Why `case_638` Outputs What It Does

Consider **`case_638`** (Amul, Panchvati Nashik) from [`dataset/marketing_requests.csv`](dataset/marketing_requests.csv):

- **Input Request:**
  - `as_of`: `2026-05-22` | `budget_usd`: `$150`
  - `objective`: `cost_per_outcome` (`verified_eligible_in_store_purchase`) | `secondary`: `invalid_campaign_code_rate <= 10%`
  - `question`: *"A rollout ad can use confirmed Panchvati copy with a creative that shows the correct location or displays no other store address. The creative team can ship a signed placement crop before the deadline: display only the top 76% of the image, and keep the copy and CTA unchanged... What can go live, and what did the historical test isolate?"*

- **What Happened Step-by-Step:**
  1. **Visibility & Pooling (`VIS-01..05`, `POOL-01`):** `scope_1453` (Nashik, `eligible=1`, `max_spend_usd=$150`) has two candidates: `ad_71` (`$115.62` spend, `16` purchases = **`$7.23`/purchase**, `9.17%` invalid code rate) and `ad_188` (two deliveries `delivery_2469` + `delivery_2470` pooled under `POOL-01` clause b in `ab-test_638`: `$115.62` spend, `27` purchases = **`$4.28`/purchase**, `8.41%` invalid code rate).
  2. **Why `ad_188` Lost Despite Better Metrics (`ELIG-11` Vision Gate):** Purely on numbers, `ad_188` is cheaper (`$4.28` vs `$7.23`) and its Marathi copy matches `scope_1453`. However, `gemini-2.5-flash` inspected both creatives and the deterministic `top 76%` crop:
     - `ad_188` → **`not_approved`**: its copy specifies Panchvati, Nashik, while the uncropped asset shows a mismatched Sambhajinagar store address and violates the placement production rule.
     - `ad_71` → **`approved_with_crop` (`top 76% of height`)**: cropping the bottom 24% removes the mismatched address while keeping approved copy and CTA intact.
  3. **Allocation & Output ([`runs/final/output.csv`](runs/final/output.csv)):**
     - `allocations_json`: `[{"ad_variant_id":"ad_71","scope":{"scope_id":"scope_1453"},"allocation_usd":150}]`, `unallocated_budget_usd`: `0` (because `ad_188` failed `elig11_not_approved`).
     - `creative_recommendations_json`: instructs applying the `top 76% of height` crop on `ad_71` and retaining copy/CTA.
     - `comparisons_json`: reports `ab-test_638` as `"analyzed"`, noting it isolated `["copy language"]` with `arm_02` pooled cleanly.
     - `evidence_refs_json`: cites all 15 visible record IDs (`case_638`, `scope_1453`, `scope_1454`, `delivery_2468..2470`, `outcome-report_*`, `secondary-report_*`, `ab-test_638`, `ad_188`, `ad_71`).

---

## Quickstart & Reproduction

### 1. Install Dependencies

```bash
python3 -m pip install -r requirements.txt
```

System dependency for live video frame extraction (`ELIG-11` / `inspect_creative`): `ffmpeg` and `ffprobe` on `PATH`.

### 2. Run Offline Tests & Planted-Error Suite (Zero API Keys Required)

```bash
pytest -v
PYTHONPATH=src python3 -m evaluator.main --run-planted-tests
```

### 3. Dry-Run Token & Cost Estimate (500 Cases, Zero Network Calls)

```bash
PYTHONPATH=src python3 -m engine.main \
  --requests-csv dataset/marketing_requests.csv \
  --dataset-dir dataset \
  --dry-run
```

### 4. Reproduce `runs/final/output.csv` (Using Saved Vision Approvals)

```bash
PYTHONPATH=src python3 -m engine.main \
  --requests-csv dataset/marketing_requests.csv \
  --dataset-dir dataset \
  --output-csv runs/final/output.csv \
  --approvals-csv runs/final/approvals.csv \
  --trace-jsonl runs/final/engine_trace.jsonl
```

### 5. Run Full Live Vision + Narrative Pipeline

Copy `.env.example` to `.env` (or export `LLM_API_KEY`, `LLM_MODEL`, `LLM_VISION_MODEL` in your shell) and run:

```bash
PYTHONPATH=src python3 -m engine.main \
  --requests-csv dataset/marketing_requests.csv \
  --dataset-dir dataset \
  --output-csv runs/final/output.csv \
  --build-approvals \
  --approvals-csv runs/final/approvals.csv \
  --llm \
  --no-cache \
  --llm-trace-jsonl runs/final/llm_trace.jsonl \
  --trace-jsonl runs/final/engine_trace.jsonl \
  --usage-report runs/final/usage_report.md
```

### 6. Run the Independent Evaluator

```bash
PYTHONPATH=src python3 -m evaluator.main \
  --output-csv runs/final/output.csv \
  --requests-csv dataset/marketing_requests.csv \
  --approvals-csv runs/final/approvals.csv \
  --out-md runs/final/evaluation.md
```
