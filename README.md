# Ads-Orchestrate

A marketing budget-allocation system evaluated across **30 client campaigns** and **500 decision requests**, combining a **deterministic optimization engine**, **bounded multimodal & tool-using LLM agents**, and an **independent zero-engine-import evaluator**.

- **51 / 51** offline unit & integration tests passing (`pytest`)
- **10 / 10** planted-bug evaluator checks passing
- **139 / 139** live multimodal `ELIG-11` vision reviews (`gemini-2.5-flash`) with 0 API errors
- **497 PASS | 3 FLAG | 0 FAIL** across all 500 scored requests ([runs/final/evaluation.md](runs/final/evaluation.md))

---

## 1. Plain-English Mental Model (No Ad-Tech Context Needed)

Think of a marketing agency on budget-review day: each client has remaining ad dollars and several ads running across different cities, platforms, and audiences. The system decides **which ads to fund, where to run them, how many dollars each gets, and what to fix or A/B test next**.

| Term | Plain-English Meaning | Where It Lives |
| --- | --- | --- |
| **Campaign** | A brand's overall marketing goal (e.g., `campaign_16`: Amul driving nearby shoppers in Maharashtra into ice-cream parlours). | [`dataset/campaign_briefs/`](dataset/campaign_briefs/) |
| **Creative (Ad)** | The actual ad a person sees: text caption (`ad_copy`), button (`cta`, e.g., `"Learn more"`), and image, carousel, or video (`media_path`). Example: `ad_71` (English caption) vs. `ad_188` (Marathi caption). | [`dataset/ads.sqlite`](dataset/ads.sqlite) + [`dataset/media/`](dataset/media/) |
| **Scope (`scope_id`)** | A specific targeting slot where an ad can run—defined by country/city, platform, placement, device, language, age band, whether the slot is open (`eligible = 1` vs `0`), and its spend ceiling (`max_spend_usd`). **You never fund an ad in isolation; you fund an `(ad, scope)` pair.** | [`dataset/case_scopes.sqlite`](dataset/case_scopes.sqlite) |
| **Request (`case_id`)** | One budget decision on a snapshot date (`as_of`), specifying `budget_usd`, the primary goal (`objective`), a safety guardrail (`secondary_metric`), and a natural-language `question`. | [`dataset/marketing_requests.csv`](dataset/marketing_requests.csv) |
| **Outputs (`output.csv`)** | One complete decision row per request: funded `(ad, scope)` dollars, leftover `unallocated_budget_usd`, metrics, creative edits, A/B test findings/proposals, cited record IDs, and `rationale`. | [`runs/final/output.csv`](runs/final/output.csv) |

---

## 2. Step-by-Step Pipeline: What Happens & Where the LLM Fits

```mermaid
flowchart LR
    R["Request Row + as_of Cutoff<br/>(marketing_requests.csv)"] --> V["1. Visibility<br/>(Time-Travel Blinders)"]
    V --> P["2. Scopes & Pooling<br/>(Can Batches Merge?)"]
    P --> Q["3. Parse question Prompt<br/>(CSV Switch Registries)"]
    Q --> E{"4. Creative Rule<br/>Triggered?"}
    E -- Yes --> LLM1["LLM Agent 1: Vision Check<br/>(Copy, Crops, Video Frames)"]
    E -- No --> M["5. Score, Compare & Allocate<br/>(Exact Fraction Math + Caps)"]
    LLM1 -- "Fail-Closed Gate" --> M
    M --> X["6. Extras & A/B Analysis<br/>(Test Cost, Deadlines, Stress-Tests)"]
    X --> G{"7. Narrative Gate<br/>& --llm enabled?"}
    G -- Yes --> LLM2["LLM Agent 2: 5 Read-Only Tools<br/>+ Grounded Writer & Verifier"]
    G -- No --> O["output.csv"]
    LLM2 --> O
    O --> EV["8. Independent Evaluator<br/>(Zero Engine Imports)"]
```

### Step 1 — Visibility: "Put on Time-Travel Blinders" (`VIS-01..05`)
Imagine making a spending call today (`as_of = 2026-05-22`). The SQLite history also contains reports published *after* that date, rows whose counts are still `NULL` (`pending` settlement), and provisional operational dashboard exports that haven't passed reconciliation.
- **What happens:** Python filters every SQLite table (`delivery_report`, `outcome_reports`, `secondary_reports`, `ad_limits`, `ab_tests`, `video_segment_metrics`) strictly to `<= as_of`, drops non-qualifying exports before picking the latest report, and marks unsettled rows `pending` so today's budget is never gambled on future or unconfirmed data.

### Step 2 — Scopes & Pooling: "Which Slots Are Open, and Can Split Runs Merge?" (`ELIG-01..05`, `POOL-01`)
- **Scope classification:** Separates open client slots (`eligible = 1`), closed client slots (`eligible = 0`), and competitor benchmark slots (`case_id IS NULL`, used only for qualitative/benchmark comparison, never funded).
- **What is pooling?** Sometimes the same `(ad, scope)` ran across multiple delivery rows on the same day (e.g., `ad_188` in `scope_1453` split across `delivery_2469` for `$69.37` and `delivery_2470` for `$46.25`). **Pooling** decides whether it is mathematically valid to sum them into one combined sample (`$115.62` spend, `27` outcomes):
  - **Safe to pool** when `ab_tests` confirms randomized/deduplicated assignment without overlap.
  - **Blocked from pooling** if there was automatic audience expansion, repeat-shopper overlap, or an open publisher/migration check—because merging contaminated batches double-counts users and corrupts conversion rates.

### Step 3 — Why the `question` Prompt Is Critical (`src/engine/switches.py`, `rules/template_tables/`)
SQLite tables only hold historical numbers and caps. **The `question` text supplies live business rules and what the client is asking right now**—such as:
- A market closing today (*"Boston is closed for this buy"*),
- A shared cap across two ads or an indivisible all-or-nothing block,
- A visual/copy compliance rule or approved crop (*"display only the top 76% of the image"*), or
- A follow-up question (*"what did the historical test isolate?"* or *"can the remaining balance afford a two-arm test before Friday?"*).

Python normalizes every sentence in `question` and `ad_limits.reason` against four audited registries in [`rules/template_tables/`](rules/template_tables/) (`0` unknown templates across all 500 cases) and cross-checks them against the database (`PREC-01`: the stricter rule always wins).

### Step 4 — Why Use an LLM in a Deterministic Pipeline? (Agent 1: Vision Review, `ELIG-11`)
Arithmetic, date cutoffs, and budget sizing should **never** be guessed by an LLM—Python owns all calculations. The LLM is strictly scoped to tasks deterministic code cannot do:

- **Vision Compliance Gate ([`src/agent/elig11.py`](src/agent/elig11.py)):** When a placement creative rule applies, Python inspects `ads.ad_copy`, `ads.cta`, carousel images, a deterministic `top N%` crop preview (if authorized), or `ffmpeg`-extracted video frames from visible `video_segment_metrics` windows (`reported_on <= as_of`).
- `gemini-2.5-flash` returns a structured decision: `approved`, `approved_with_crop`, `not_approved`, or `unverified`.
- **Fail-closed:** Python enforces that decision in `ALLOC-01`. If a required placement is `not_approved`, `unverified`, or `missing`, Python blocks funding—the LLM never picks dollar amounts.

### Step 5 — How Ads Are Compared, Ranked, & What Happens If a "Better" Ad Exists (`MET-01..07`, `ALLOC-01..08`)
1. **Qualification Gate (`ALLOC-01`):** A candidate `(ad, scope)` enters the comparison *only* if its scope is eligible, primary metrics are `confirmed`, every secondary safety guardrail passes (computed with exact rational `Fraction` math, never float rounding), and `ELIG-11` approves it.
2. **Per-Dollar Ranking (`ALLOC-02`):** Survivors are compared on marginal return **per dollar**:
   - `cost_per_outcome`: lowest `spend / outcomes` wins (cheapest customer).
   - `max_confirmed_outcomes`: highest `outcomes / spend` wins.
   - `net_value`: highest `(outcomes × unit_value − spend) / spend` wins.
   - Ties break deterministically (`ALLOC-03`: safer secondary margin → more confirmed outcomes → higher historical spend → ID order).
3. **Budget Fill (`ALLOC-04`):** Python funds rank #1 up to its `ad_limits` cap, shared `scope` pool, or remaining `budget_usd`; any leftover money flows to rank #2, and so on (or selects the optimal indivisible block / non-proratable bundle when required).
4. **What if something "better" exists or comes along?**
   - *Better and compliant right now:* It automatically ranks #1 and takes the budget first.
   - *Better numbers on paper, but fails a safety limit or creative rule:* Disqualified—the best **compliant** ad wins instead (shown in `case_638` below).
   - *Looks cheaper, but its secondary report is still `pending` (`EXT-02`):* Excluded from today's spend; `rationale` calculates whether it *could* beat today's winner once settled.
   - *A better edit or video opening is spotted (`EXT-05`, `EXT-11`):* Proposed as a controlled follow-up A/B test in `comparisons_json`, along with whether `unallocated_budget_usd` and the deadline cover it.

### Step 6 & 7 — Analytical Extras & Tool-Using Narrative Agent (`EXT-01..14`, `src/agent/writer.py`)
- Python deterministically computes tolerance stress-tests (`+k` failures), completed A/B test isolation checks, test cost/deadline feasibility, and video segment CTA engagement.
- When `--llm` is enabled on gated analytical/creative cases, **Agent 2** ([`writer.py`](src/agent/writer.py)) calls up to 4 of 5 read-only, `case_id`- and `as_of`-scoped tools ([`tools.py`](src/agent/tools.py): `get_brief`, `get_performance_summary`, `inspect_creative`, `get_video_segments`, `get_ab_test`) and writes JSON prose using `{{fact_id}}` placeholders. [`verifier.py`](src/agent/verifier.py) checks every number, date, timestamp, and `source_id` against deterministic facts (1 repair retry + per-field fallback) and never touches `allocations_json`, `unallocated_budget_usd`, or `decision_metrics_json`.

*(Note: [`runs/final/output.csv`](runs/final/output.csv) pairs the 139 live `gemini-2.5-flash` `ELIG-11` vision approvals from [`runs/final/approvals.csv`](runs/final/approvals.csv) with verified deterministic prose templates; live `--llm` narrative mode is verified offline in [`tests/test_phase2c.py`](tests/test_phase2c.py).)*

### Step 8 — Independent Zero-Import Evaluator (`src/evaluator/`)
Independently re-reads the raw dataset and `output.csv`—importing **zero** modules from `src/engine/` or `src/agent/` (enforced by `test_no_engine_imports`)—to verify formatting, citations (`E1..E4`), LP/block/bundle optimality (`D1..D8`), and prose numbers/reasoning (`R1..R7`).

---

## 3. Concrete Walkthrough: Why `case_638` Outputs What It Does

Let's trace one real request end-to-end: **`case_638`** (Amul, `campaign_16`).

- **The Setup:**
  - **Scope (`scope_1453`):** Nashik, Facebook Feed, Android, Marathi-preferring shoppers `18+`, `eligible = 1`, `max_spend_usd = $150`. (`scope_1454`, Parbhani, has `eligible = 0`.)
  - **Budget & Goal:** `$150` to minimize `cost_per_outcome` (`verified_eligible_in_store_purchase`) while keeping `invalid_campaign_code_rate <= 10%` as of `2026-05-22`.
  - **The Two Ads (Creatives):**
    - **`ad_71`:** English caption (*"In Panchvati, Nashik? Visit the Amul Scooping Parlour..."*) + storefront photo `nashik-scooping-parlour-1931441694681199.jpg`.
    - **`ad_188`:** Marathi caption (*"पंचवटी, नाशिकमध्ये आहात?..."*) + the **same** storefront photo.
  - **The `question` Prompt:** *"A rollout ad can use confirmed Panchvati copy with a creative that shows the correct location or displays no other store address. The creative team can ship a signed placement crop before the deadline: display only the top 76% of the image, and keep the copy and CTA unchanged... What can go live, and what did the historical test isolate?"*

- **Step-by-Step Decision:**
  1. **Metrics & Pooling:**
     - `ad_71` (`delivery_2468`): `$115.62` spend, `16` purchases = **`$7.23`/purchase**, `10/109 = 9.17% <= 10%` invalid codes.
     - `ad_188` (`delivery_2469` + `delivery_2470`, pooled cleanly under `POOL-01` clause b as `arm_02` of `ab-test_638`): `$115.62` spend, `27` purchases = **`$4.28`/purchase**, `9/107 = 8.41% <= 10%` invalid codes.
  2. **Why `ad_188` Lost Despite Better Numbers (`ELIG-11`):** On pure performance (`$4.28` vs `$7.23`) and language alignment (Marathi copy for a Marathi audience), `ad_188` looks like the clear winner. However, the uncropped storefront photo contains a Sambhajinagar store address at the bottom, and the `question` requires checking the asset + production rule before authorizing spend. In [`runs/final/approvals.csv`](runs/final/approvals.csv), `gemini-2.5-flash` evaluated both candidates with the `top 76%` crop:
     - `ad_188` → **`not_approved`** (flagged mismatched address against the Panchvati production rule).
     - `ad_71` → **`approved_with_crop`** (`top 76% of height` removes the bottom 24% address while keeping copy and CTA unchanged).
  3. **Final Output in [`runs/final/output.csv`](runs/final/output.csv):**
     - `allocations_json`: `[{"ad_variant_id":"ad_71","scope":{"scope_id":"scope_1453"},"allocation_usd":150}]` (`ad_188` blocked by `elig11_not_approved`).
     - `unallocated_budget_usd`: `0`.
     - `creative_recommendations_json`: instructs using the `top 76% of height` crop on `ad_71` and retaining copy/CTA.
     - `comparisons_json`: analyzes `ab-test_638`, showing `arm_02` pooled cleanly and isolated `["copy language"]` (English → Marathi).
     - `evidence_refs_json`: cites all 15 visible record IDs (`case_638`, `scope_1453`, `scope_1454`, `delivery_2468..2470`, `outcome-report_*`, `secondary-report_*`, `ab-test_638`, `ad_188`, `ad_71`).

---

## 4. Repository Structure

```text
.
├── rules/                  # Authoritative domain specification & runtime CSV registries
│   ├── rulebook.md         # Formal rules (VIS-*, ELIG-*, MET-*, POOL-*, ALLOC-*, EXT-*)
│   ├── case_switches.md    # Structured switch contract (SW-01..SW-18)
│   ├── ambiguities.md      # Documented rule/dataset edge cases
│   ├── elig11_cases.csv    # 70-case index of placement creative approval requirements
│   └── template_tables/    # Normalized sentence/clause CSVs read by src/engine/templates.py
├── src/
│   ├── engine/             # Deterministic allocation engine
│   ├── agent/              # Multimodal ELIG-11 review, 5 read-only tools, writer, verifier
│   └── evaluator/          # Zero-engine-import independent evaluator
├── dataset/                # 500 requests, 30 campaign briefs, 7 SQLite DBs, creative media
├── runs/final/             # 500-row output.csv, approvals.csv, traces, evaluation & usage reports
├── tests/                  # Offline unit, integration, and evaluator isolation tests
└── docs/                   # Challenge spec & output JSON schema guide
```

---

## 5. Quickstart & Reproduction

### Install Dependencies

```bash
python3 -m pip install -r requirements.txt
```

System dependency for live video frame extraction (`ELIG-11` / `inspect_creative`): `ffmpeg` and `ffprobe` on `PATH`.

### Offline Tests & Planted-Error Suite (Zero API Keys Required)

```bash
pytest -v
PYTHONPATH=src python3 -m evaluator.main --run-planted-tests
```

### Dry-Run Token & Cost Estimate (500 Cases, Zero Network Calls)

```bash
PYTHONPATH=src python3 -m engine.main \
  --requests-csv dataset/marketing_requests.csv \
  --dataset-dir dataset \
  --dry-run
```

### Reproduce `runs/final/output.csv` (Using Saved Vision Approvals)

```bash
PYTHONPATH=src python3 -m engine.main \
  --requests-csv dataset/marketing_requests.csv \
  --dataset-dir dataset \
  --output-csv runs/final/output.csv \
  --approvals-csv runs/final/approvals.csv \
  --trace-jsonl runs/final/engine_trace.jsonl
```

### Full Live Vision + Narrative Pipeline

Copy `.env.example` to `.env` (or export `LLM_API_KEY`, `LLM_MODEL`, `LLM_VISION_MODEL`) and run:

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

### Independent Evaluator

```bash
PYTHONPATH=src python3 -m evaluator.main \
  --output-csv runs/final/output.csv \
  --requests-csv dataset/marketing_requests.csv \
  --approvals-csv runs/final/approvals.csv \
  --out-md runs/final/evaluation.md
```
