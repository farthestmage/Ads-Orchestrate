# Case Switches Contract (LLM ↔ Deterministic Engine)

This document defines the strict structured interface (**"case switches"**) between the question parser (dual-path: deterministic regex/keyword baseline + LLM extractor) and the deterministic calculation engine implementing `code/rulebook.md`.

Every extra requirement, override, or analytical question asked in `marketing_requests.csv` / `sample_marketing_requests.csv` (`question` column) maps 1:1 to a switch below, a required **verbatim justifying quote**, and a **database cross-check signal**.

---

## 1. Contract Invariants (Mandatory for Every Switch)

1. **Verbatim Quote Verification (`evidence_quote`):**
   - Whenever any boolean switch is `true` or any value field is non-null, the LLM **must** return `evidence_quote` (or per-item `quote`) copied verbatim from `question`.
   - Python code validates `normalize_ws(quote) in normalize_ws(question)` (case-sensitive or normalized quotes/dashes). Any switch lacking a valid substring match is rejected (`invalid_quote`) and re-queued or resolved via the deterministic extractor.
2. **Dual-Extractor Architecture (Regex/Keyword Baseline + LLM):**
   - **Pass 1 (Zero-Token Baseline):** Run deterministic regex/keyword rules across `question` to produce `baseline_switches`.
   - **Pass 2 (LLM Extraction):**
     - On straightforward cases where `baseline_switches` finds zero complex value extractions and matches DB signals cleanly, the LLM only needs to confirm or fill creative/test phrasing (`varied_focus`, `held_fixed`).
     - Whenever `baseline_switches` and LLM outputs disagree on any switch's boolean state or extracted number/date, the case is flagged `extractor_disagreement` for reconciliation (and logged in evaluation).
3. **Database Cross-Check & Conflict Resolution:**
   - Every switch runs a paired deterministic check against the SQLite/CSV records visible at `as_of`.
   - Cross-check conflicts resolve strictly under `code/rulebook.md` **`PREC-01`** (*question can narrow, never widen DB caps/eligibility/limits; more-restrictive-wins*) and **`ABST-01`** (*abstain only if disagreement flips which placement wins; otherwise follow DB + stricter reading and flag in `rationale`*).

---

## 2. Switch Catalog & Cross-Check Matrix

### Group A: Booking Mode, Projection, & Hidden Economics

#### `SW-01` · `block_mode`
- **Schema:**
  ```json
  {"enabled": false, "allow_partial": true, "evidence_quote": null}
  ```
- **When to set (`question` trigger):** Question specifies indivisible / full-budget / all-or-nothing bookings, e.g., *"reservations are full-budget alternatives"*, *"book at most one complete block"*, *"no partial blocks"*, *"one more \$125 block"*.
- **Primary DB Cross-Check:** Inspect active `ad_limits.reason` (`effective_on <= as_of AND reported_on <= as_of`) for templated reservation/indivisible wording (e.g., `"Signed account finance terms for this full $... booking"`, `"for this reservation only"`, `"indivisible"`).
- **Secondary Tie-Breaker Only:** `ad_limits.max_spend_usd == request.budget_usd` across competing variants (never used alone to trigger `block_mode`).
- **Rulebook Hook:** `ALLOC-07` (`block_mode`), `ALLOC-06`.

#### `SW-02` · `bundle_mode`
- **Schema:**
  ```json
  {
    "enabled": false,
    "options": [
      {
        "label": "str",
        "legs": [{"scope_region": "str", "ad_id": "str", "spend_usd": 0.0, "projected_outcomes": 0, "projected_sec_num": 0, "projected_sec_den": 0}],
        "overlaps_with": ["str"]
      }
    ],
    "cannot_prorate": true,
    "evidence_quote": null
  }
  ```
- **When to set (`question` trigger):** Question presents discrete fixed booking options / bundles with explicit spends, projected outcomes, and secondary counts (e.g., *"three fixed booking options"*, *"The bundle overlaps both standalone buys"*, *"cannot be prorated"*).
- **Primary DB Cross-Check:** Verify all referenced `ad_id`s and `scope_id`s exist in `case_scopes` (`eligible == 1`) and `delivery_report`; check `case_scopes.max_spend_usd` and active `ad_limits.max_spend_usd` against each option's leg spend.
- **Rulebook Hook:** `ALLOC-08`.

#### `SW-03` · `projection_needed`
- **Schema:**
  ```json
  {"enabled": false, "quoted_budget_usd": null, "round_down": true, "evidence_quote": null}
  ```
- **When to set (`question` trigger):** Question asks to project/scale outcomes to a quoted spend/block price or mentions *"project whole qualifying outcomes by multiplying... and rounding down"* / *"expected retained mix"*.
- **Primary DB Cross-Check:** Active `ad_limits.reason` contains reservation/signed-terms projection context or `SW-01` (`block_mode.enabled == true`).
- **Secondary Tie-Breaker Only:** `request.budget_usd != delivery_report.spend_usd` (true on nearly all cases; never triggers `projection_needed` alone).
- **Rulebook Hook:** `EXT-03`, `MET-03` (`projected`).

#### `SW-04` · `hidden_per_ad_values`
- **Schema:**
  ```json
  {
    "enabled": false,
    "per_ad_contributions": {
      "ad_XX": {"contribution_usd": 0.0, "effective_on": "YYYY-MM-DD|null", "already_net_of_incentive": false}
    },
    "evidence_quote": null
  }
  ```
- **When to set (`question` trigger):** Question provides per-unit/order signed contribution per `ad_id` (e.g., *"\$22 per qualifying unit for ad_09 and \$25 for ad_11. These amounts already reflect returns and offer credits"*).
- **Primary DB Cross-Check:** `request.objective == 'net_value'` AND `request.outcome_value_usd` is blank (`""`), and/or active `ad_limits.reason` (`effective_on <= as_of`) specifies per-order contribution before `incentive_cost_usd` (`already_net_of_incentive = false`). Verify any `effective_on` in question `<= as_of`.
- **Rulebook Hook:** `MET-01`, `MET-07`, `VIS-02`.

---

### Group B: Caps, Exclusions, & Eligibility Gates

#### `SW-05` · `question_exclusions`
- **Schema:**
  ```json
  {
    "enabled": false,
    "excluded_targets": [
      {"target_type": "region|scope_id|ad_id", "value": "str", "quote": "str"}
    ]
  }
  ```
- **When to set (`question` trigger):** Question explicitly excludes or closes a market, route, or variant (e.g., *"Boston is closed for this buy"*, *"West Midlands dealer has stopped taking appointments"*, *"Los Angeles has run out of pickup slots"*).
- **Primary DB Cross-Check:** Compare against `case_scopes.eligible == 0`, `case_scopes.max_spend_usd == 0`, or active `ad_limits.max_spend_usd == 0`. Under `PREC-01`, question exclusion narrows eligibility even if DB `max_spend_usd > 0`; under `ABST-01`, flag discrepancy or abstain if it flips the winner without corroboration.
- **Rulebook Hook:** `ALLOC-01`, `PREC-01`, `ABST-01`, `EXT-09`.

#### `SW-06` · `shared_ad_group_cap`
- **Schema:**
  ```json
  {
    "enabled": false,
    "ad_ids": ["ad_XX", "ad_YY"],
    "versions": [{"effective_on": "YYYY-MM-DD", "max_spend_usd": 0.0}],
    "evidence_quote": null
  }
  ```
- **When to set (`question` trigger):** Question states a shared cap covering multiple ads together with effective date(s) (e.g., *"The shared cap covers ad_135 and ad_136 together. The shared cap published and effective on 2026-10-05 is \$110"*).
- **Primary DB Cross-Check:** Verify all listed `ad_ids` exist in the case's `delivery_report`; filter versions by `effective_on <= as_of` and take the latest; compare sum of active individual `ad_limits` (`max_spend_usd`) against the shared cap (`PREC-01`: stricter total cap binds).
- **Rulebook Hook:** `ELIG-08`, `PREC-01`, `ALLOC-04`.

#### `SW-07` · `min_confirmed_outcomes`
- **Schema:**
  ```json
  {"enabled": false, "min_outcomes": 0, "evidence_quote": null}
  ```
- **When to set (`question` trigger):** Question requires a minimum confirmed outcome count before funding an option (e.g., *"Require at least 9 confirmed outcomes before funding an unproven option"*).
- **Primary DB Cross-Check:** Check `outcome_reports.count` (`stage == 'outcome'`, `reported_on <= as_of`) for every candidate against `min_outcomes`.
- **Rulebook Hook:** `ELIG-09`, `ALLOC-01`.

#### `SW-08` · `extra_secondary_cap`
- **Schema:**
  ```json
  {
    "enabled": false,
    "limits": [
      {"metric_description": "str", "operator": "<=|>=|==", "limit_pct": 0.0, "scope_level": "per_market|rollout|audit", "quote": "str"}
    ]
  }
  ```
- **When to set (`question` trigger):** Question specifies an additional or stricter secondary threshold beyond or complementing the CSV column (e.g., *"There is also a 12% uninstall cap in every funded market"*, *"The audited rate must be at least 82%"*, *"Require zero live-mode misroutes"*).
- **Primary DB Cross-Check:** Match `marketing_requests.secondary_metric`, `secondary_operator`, `secondary_limit_pct`, and all `secondary_reports.metric` rows linked to the case's deliveries (`reported_on <= as_of`). Apply `PREC-01` (stricter limit governs).
- **Rulebook Hook:** `ELIG-10`, `MET-04`, `PREC-01`.

#### `SW-09` · `placement_creative_approval`
- **Schema:**
  ```json
  {
    "enabled": false,
    "required_creative_rule": "str|null",
    "approved_crop": "str|null",
    "production_locked": false,
    "evidence_quote": null
  }
  ```
- **When to set (`question` trigger):** Question states placement approval requires specific copy/visual/product/location elements (e.g., *"Placement approval requires the shipped creative to use..."*), sound-off legibility, or specifies an approved crop / production lock (e.g., *"display only the top 76% of the image"*, *"production is locked"*).
- **Primary DB Cross-Check:** Check active `ad_limits.reason` for trafficking/creative handoff rules, and inspect `ads` (`ad_copy`, `cta`, `media_path`) + `media/*` assets for every candidate `ad_id`.
- **Rulebook Hook:** `ELIG-11`, `ALLOC-01`.

---

### Group C: A/B Comparisons, Proposed Tests, Cost & Timing

#### `SW-10` · `analyze_completed_test`
- **Schema:**
  ```json
  {"enabled": false, "comparison_id_hint": null, "focus_claim": "str|null", "evidence_quote": null}
  ```
- **When to set (`question` trigger):** Question asks to review/explain a completed A/B test, lift report, or whether a specific edit deserves credit (e.g., *"using the completed Boston comparison"*, *"what did the historical test isolate?"*, *"Can we credit the new opening..."*).
- **Primary DB Cross-Check:** Query `ab_tests` joined via `delivery_report` → `case_scopes` (`case_id`) with `ab_tests.reported_on <= as_of`. Verify `ab_tests.changed_element` and `held_fixed` to check whether a single element was isolated.
- **Rulebook Hook:** `EXT-07`, `OUT-03`.

#### `SW-11` · `test_requested_and_focus`
- **Schema:**
  ```json
  {
    "enabled": false,
    "varied_focus": "str|null",
    "target_ad_id": "str|null",
    "target_scope_region": "str|null",
    "evidence_quote": null
  }
  ```
- **When to set (`question` trigger):** Question asks to propose, draft, design, or sketch a future A/B test or follow-up experiment, and indicates what element to vary (opening shot, verification sentence, copy language, cup count, offer, etc.).
- **Primary DB Cross-Check:** Check campaign `ads` (`ad_copy`, `cta`, `media_path`), `video_segment_metrics` (if video/opening focus), and prior `ab_tests` (if follow-up test) to populate `arms`, `varied`, `held_fixed`, and `decision_rule`.
- **Rulebook Hook:** `EXT-05`, `OUT-03`.

#### `SW-12` · `test_prices_and_fees`
- **Schema:**
  ```json
  {
    "enabled": false,
    "arm_cost_usd": null,
    "num_arms": 2,
    "min_per_arm_usd": null,
    "one_time_fee_usd": 0.0,
    "total_quoted_usd": null,
    "evidence_quote": null
  }
  ```
- **When to set (`question` trigger):** Question specifies test pricing, minimum spend per arm, setup/readout fees, or asks whether remaining budget covers the test (e.g., *"reserve an experiment at \$25 of media for each arm"*, *"requires at least \$32 of media per arm"*, *"with the setup and settlement included"*).
- **Primary DB Cross-Check:** Also parse active `ad_limits.reason` (`effective_on <= as_of`) for signed test quotes (`"Media is $23 per arm with no setup charge"`, `"agreed media floor is $22 for each arm and the experiment readout setup is $6 once"`). Cross-check `available_for_test_usd = unallocated_budget_usd` (`ALLOC-05`).
- **Rulebook Hook:** `EXT-05`, `OUT-03`.

#### `SW-13` · `test_deadline`
- **Schema:**
  ```json
  {
    "enabled": false,
    "target_date": "YYYY-MM-DD|null",
    "start_date": "YYYY-MM-DD|null",
    "delivery_days": null,
    "reporting_lag_days": null,
    "needed_per_arm": null,
    "available_per_arm": null,
    "daily_rate_per_arm": null,
    "evidence_quote": null
  }
  ```
- **When to set (`question` trigger):** Question gives a review/readout date or asks whether a test can settle in time before a deadline / `decision_deadline` (e.g., *"by the January 31 result deadline"*, *"have a result by that review"*, *"whether the budget and any stated review date support it"*).
- **Primary DB Cross-Check:**
  - Delivery duration (`delivery_days` or `needed_per_arm`, `available_per_arm`, `daily_rate_per_arm`) and `reporting_lag_days` do **not** exist in performance tables; extract them from `question` and/or active `ad_limits.reason` (`effective_on <= as_of`, e.g., `case_88`, `case_426`, `case_459`).
  - Keep **only `secondary_reports.window_days`** from the DB as the settlement window fallback when `reporting_lag_days` is not explicitly stated.
  - Cross-check `target_date` against `request.decision_deadline` when no explicit date is stated in text.
- **Rulebook Hook:** `EXT-06`, `OUT-03`.

#### `SW-14` · `pooling_assessment_requested`
- **Schema:**
  ```json
  {"enabled": false, "evidence_quote": null}
  ```
- **When to set (`question` trigger):** Question asks whether multiple deliveries/blocks can be combined/pooled or whether lift can be credited across multi-batch deliveries (e.g., *"Review the two delivery blocks behind the reported caption lift"*).
- **Primary DB Cross-Check:** Detect >1 visible `delivery_report` rows for the same `(scope_id, ad_id)` or >1 `delivery_id` per `arm_id` in `ab_tests`; inspect `ab_tests.assignment_method` for disjoint reconciliation vs. audience expansion/overlap.
- **Rulebook Hook:** `POOL-01`.

---

### Group D: Diagnostics, Attribution, & Analytical Extras

#### `SW-15` · `pending_counterfactual`
- **Schema:**
  ```json
  {"enabled": false, "target_hint": "str|null", "evidence_quote": null}
  ```
- **When to set (`question` trigger):** Question asks whether a pending/unsettled variant would beat the current winner or change today's booking if it cleared the secondary limit (e.g., *"check whether tomorrow's pending variant would beat it... if that variant cleared the uninstall limit"*, *"Explain why the pending Seattle text result cannot change today's booking"*).
- **Primary DB Cross-Check:** Confirm at least one candidate in the case's eligible scopes has `secondary.status == "pending"` or `primary.status == "pending"` at `as_of` (`VIS-04`).
- **Rulebook Hook:** `EXT-02`.

#### `SW-16` · `source_attribution`
- **Schema:**
  ```json
  {"enabled": false, "cited_count": null, "claimed_label": "str|null", "evidence_quote": null}
  ```
- **When to set (`question` trigger):** Question asks to trace where a reported number/row came from or why a surface label (like city name alone) gives the wrong answer (e.g., *"copied the 30 Chicago kit requests... Find the delivery those requests came from and check whether that audience can be booked"*).
- **Primary DB Cross-Check:** Search `outcome_reports.count` (across both `stage == 'outcome'` and `stage == 'funnel'`, `reported_on <= as_of`) across all `case_scopes` for `case_id` (both `eligible == 1` and `eligible == 0`) to locate the exact `delivery_id` and `scope_id`.
- **Rulebook Hook:** `EXT-12`, `ELIG-01`.

#### `SW-17` · `measurement_caveat_present`
- **Schema:**
  ```json
  {"enabled": false, "non_qualifying_metric_hint": "str|null", "evidence_quote": null}
  ```
- **When to set (`question` trigger):** Question warns that a deck/dashboard/chart counts non-qualifying events (scans, clicks, scheduled announcements, 48h window, repeated households) or asks why funnel counts and the final result disagree.
- **Primary DB Cross-Check:** Inspect `outcome_reports` (`stage == 'funnel'` vs `'outcome'`, `measurement_definition`) and any `reference_delivery_extract` (`SW-23`).
- **Rulebook Hook:** `EXT-12`.

#### `SW-18` · `tolerance_question`
- **Schema:**
  ```json
  {
    "enabled": false,
    "mode": "max_failures|stress_test_plus_k|margin_cushion",
    "delta_k": null,
    "target_ad_id": "str|null",
    "evidence_quote": null
  }
  ```
- **When to set (`question` trigger):** Question asks for the largest number of failures/returns a cohort can tolerate under the limit, stress-tests a rate by `+1` or `+k` events, or asks for the percentage-point cushion/gap.
- **Primary DB Cross-Check:** Confirm visible settled `secondary_reports` `(numerator, denominator)` exists at `as_of` (`D > 0`) alongside `request.secondary_limit_pct` (`<=` or `>=`).
- **Rulebook Hook:** `EXT-01`.

#### `SW-19` · `forecast_with_uncertainty`
- **Schema:**
  ```json
  {
    "enabled": false,
    "total_cohort": null,
    "adjudicated_count": null,
    "adjudicated_failures": null,
    "unresolved_count": null,
    "require_worst_case_pass": false,
    "evidence_quote": null
  }
  ```
- **When to set (`question` trigger):** Question specifies resolved vs. unresolved audit counts and asks for best-case / worst-case bounds, forecast intervals, or requires worst-case compliance under the limit (e.g., *"98 have been adjudicated and two are unresolved... Report the best- and worst-case rates"*).
- **Primary DB Cross-Check:** Cross-check `secondary_reports` (`numerator`, `denominator`) for the target delivery at `as_of` (e.g., `denominator == total_cohort`, `numerator IS NULL` pending DB row in `case_642`/`case_643`) and check `request.secondary_limit_pct`.
- **Rulebook Hook:** `EXT-14`.

#### `SW-20` · `per_100_metric_requested`
- **Schema:**
  ```json
  {"enabled": false, "evidence_quote": null}
  ```
- **When to set (`question` trigger):** Question asks to express outcomes/claims/engagement per `$100` of spend (or per 100 starts).
- **Primary DB Cross-Check:** Confirm `delivery_report.spend_usd > 0` and `outcome_reports.count` (or `video_segment_metrics.playbacks_at_start > 0`) exist for candidate deliveries.
- **Rulebook Hook:** `EXT-04`.

---

### Group E: Creatives, Language, Peers, Video, & Leftover Recovery

#### `SW-21` · `peer_benchmark_requested`
- **Schema:**
  ```json
  {"enabled": false, "peer_brand": "str|null", "evidence_quote": null}
  ```
- **When to set (`question` trigger):** Question asks whether a peer/competitor ad or similar company provides a usable benchmark or creative inspiration (e.g., *"Can we use Meesho to set an engagement target..."*, *"Review Renault's existing ads and Ford Pro UK's creative"*).
- **Primary DB Cross-Check:** Query `ads` where `campaign_id == request.campaign_id AND ad_source == 'peer'`, join via `delivery_report` to peer `case_scopes` (`case_id IS NULL AND eligible IS NULL AND max_spend_usd IS NULL`), and compare `outcome_reports.measurement_definition` and `secondary_reports.window_days` to client rules.
- **Rulebook Hook:** `ELIG-01`, `EXT-08`.

#### `SW-22` · `language_check_requested`
- **Schema:**
  ```json
  {"enabled": false, "target_languages": ["str"], "evidence_quote": null}
  ```
- **When to set (`question` trigger):** Question mentions language versions, copy language, translation, or asks whether ad copy matches the target audience's language (e.g., *"Both English and Spanish arms..."*, *"Telugu version"*).
- **Primary DB Cross-Check:** Read **both** `case_scopes.language` (if non-null) and `case_scopes.audience` (checking for `"Preferred language: ..."`, noting explicitly if `case_scopes.language` is `NULL`). Classify `ads.ad_copy` / `ads.cta` using deterministic Unicode-script/lexicon detection with **mandatory LLM fallback** for short or mixed-script copy.
- **Rulebook Hook:** `EXT-10`.

#### `SW-23` · `video_timestamp_requested`
- **Schema:**
  ```json
  {"enabled": false, "target_ad_ids": ["ad_XX"], "evidence_quote": null}
  ```
- **When to set (`question` trigger):** Question asks for a video timestamp, opening-shot edit, segment engagement, or portion played (e.g., *"propose a single opening-shot test with a timestamp"*, *"Check the portion viewers saw"*).
- **Primary DB Cross-Check:** Query `video_segment_metrics` joined via `delivery_report` (`reported_on <= as_of`) for `segment_start_ms`, `segment_end_ms`, `playbacks_at_start`, `cta_clicks`, and verify `ads.media_path` points to a video asset.
- **Rulebook Hook:** `EXT-11`, `OUT-03`.

#### `SW-24` · `reopen_or_top_up_requested`
- **Schema:**
  ```json
  {"enabled": false, "evidence_quote": null}
  ```
- **When to set (`question` trigger):** Question asks which closed/capped route to reopen or top up to absorb unused budget (e.g., *"tell the dealer which route you would ask to reopen to absorb the unused money"*, *"show which current booking could still expand"*).
- **Primary DB Cross-Check:** Confirm `unallocated_budget_usd > 0` after `ALLOC-04` and identify passing candidates constrained by `case_scopes.max_spend_usd == 0` / cap or `ad_limits.max_spend_usd`.
- **Rulebook Hook:** `EXT-09`.

#### `SW-25` · `reference_delivery_extract`
- **Schema:**
  ```json
  {"enabled": false, "delivery_id": "delivery_XXXX", "evidence_quote": null}
  ```
- **When to set (`question` trigger):** Question cites an explicit delivery extract ID (e.g., *"Use delivery_1963 as the reference extract for this review"*).
- **Primary DB Cross-Check:** Fetch `delivery_report` row for `delivery_id`, check its `case_scopes` type (`eligible == 1`, `eligible == 0`, or peer `case_id IS NULL`), `ads.ad_source`, `delivery_date <= as_of`, and visible `outcome_reports` / `secondary_reports`.
- **Rulebook Hook:** `EXT-08`, `EXT-12`.

#### `SW-26` · `new_creative_brief_requested`
- **Schema:**
  ```json
  {"enabled": false, "format_requested": "still|video|copy|null", "evidence_quote": null}
  ```
- **When to set (`question` trigger):** Question asks to write/give a creative brief for a new ad (e.g., *"needs a brief for one new still-image ad"*).
- **Primary DB Cross-Check:** Load campaign `ads` and `media/` assets to produce a `creative_recommendations_json` entry with `ad_variant_id: null`.
- **Rulebook Hook:** `EXT-13`, `OUT-03`.

---

## 3. Example Extracted Switch Payload (`case_88`)

For `case_88` (*"Approve the next IKEA bookings in New York City and Chicago, then tell us whether the balance can buy the model-check opening test in New York City. Use the current signed quote, with the setup and settlement included, and give the decision if the January 31 result deadline cannot be met."*):

```json
{
  "case_id": "case_88",
  "active_switches": {
    "test_requested_and_focus": {
      "enabled": true,
      "varied_focus": "model-check opening",
      "target_ad_id": null,
      "target_scope_region": "New York City",
      "evidence_quote": "buy the model-check opening test in New York City"
    },
    "test_prices_and_fees": {
      "enabled": true,
      "arm_cost_usd": null,
      "num_arms": 2,
      "min_per_arm_usd": null,
      "one_time_fee_usd": 0.0,
      "total_quoted_usd": null,
      "evidence_quote": "Use the current signed quote, with the setup and settlement included"
    },
    "test_deadline": {
      "enabled": true,
      "target_date": "2026-01-31",
      "start_date": null,
      "delivery_days": null,
      "reporting_lag_days": null,
      "needed_per_arm": null,
      "available_per_arm": null,
      "daily_rate_per_arm": null,
      "evidence_quote": "if the January 31 result deadline cannot be met"
    }
  },
  "db_cross_checks": {
    "ad_limit_13_reason_enriched": {
      "start_date": "2026-01-28",
      "arm_cost_usd": 22.0,
      "one_time_fee_usd": 6.0,
      "needed_per_arm": 15,
      "available_per_arm": 34,
      "daily_rate_per_arm": 18,
      "reporting_lag_days": 2,
      "secondary_window_days": 3
    },
    "extractor_disagreement": false,
    "cross_check_passed": true
  }
}
```
