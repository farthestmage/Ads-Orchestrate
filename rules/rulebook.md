# Deterministic Campaign Allocation & Evaluation Rulebook

This document is the single authoritative specification for computing outputs for any case in `dataset/sample_marketing_requests.csv` or `dataset/marketing_requests.csv`. A reader with no prior context can follow **Part 1 (Global Rules)** and **Part 2 (Conditional Rules)** in order, using the execution pipeline at the end, to derive every allocation, metric, status, comparison, and output field deterministically without guessing.

- **Part 1 — Global Rules** apply unconditionally to every case (`VIS-*`, `ELIG-*`, `MET-01`..`MET-04`, `POOL-*`, `ALLOC-01`..`ALLOC-06`, `OUT-*`, `PREC-*`, `ABST-*`).
- **Part 2 — Conditional Rules** activate only when triggered by a case switch from `code/case_switches.md` or a matching active database signal (`ELIG-08`..`ELIG-11`, `MET-07`, `ALLOC-07`..`ALLOC-08`, `EXT-01`..`EXT-14`).

Every rule uses five fixed fields: **`Rule ID`**, **`Statement`**, **`Tables Read`**, **`Confidence`** (`proven by samples` | `stated in the question text` | `inferred`), and **`Example Case`**.

---

## Part 1 — Global Rules (Always Active)

### A. Visibility

#### `VIS-01` · Request Snapshot Cutoff (`as_of`)
- **Statement:** Every case has an inclusive decision cutoff date `as_of` (`YYYY-MM-DD`). No record dated after `as_of` may be used to compute metrics, eligibility, caps, comparisons, or creative/video evidence.
- **Tables Read:** `marketing_requests.csv` / `sample_marketing_requests.csv` (`as_of`).
- **Confidence:** `proven by samples`
- **Example Case:** `case_01` (`as_of = 2026-06-05`) ignores `secondary-report_05` (`reported_on = 2026-06-08`) so Seattle `ad_12` remains `pending` at cutoff.

#### `VIS-02` · Table-Specific Visibility Gates
- **Statement:** Filter each SQLite table by its exact date gate before any join or aggregation:
  - `delivery_report`: `delivery_date <= as_of`
  - `outcome_reports`: `reported_on <= as_of`
  - `secondary_reports`: `reported_on <= as_of`
  - `ad_limits`: `effective_on <= as_of AND reported_on <= as_of`
  - `ab_tests`: `reported_on <= as_of`
  - `video_segment_metrics`: `reported_on <= as_of`
- **Tables Read:** `delivery_report.delivery_date`, `outcome_reports.reported_on`, `secondary_reports.reported_on`, `ad_limits.effective_on`, `ad_limits.reported_on`, `ab_tests.reported_on`, `video_segment_metrics.reported_on`.
- **Confidence:** `proven by samples`
- **Example Case:** `case_59` (`as_of = 2026-07-24`) excludes `ad-limit_738` (`effective_on = 2026-07-25, reported_on = 2026-07-25`) and `outcome-report_1669` (`reported_on = 2026-07-25`), keeping `ad-limit_737` (`$9.20`) and `outcome-report_1666` (`220` outcomes).

#### `VIS-03` · Report Version Selection (`outcome_reports` & `secondary_reports`)
- **Statement:** Before selecting the latest `outcome_reports` row for `(delivery_id, event)` with `reported_on <= as_of`, restrict to `stage == 'outcome'` and **exclude rows whose `measurement_definition` is a non-qualifying operational, dashboard, or provisional export** (`non_qualifying_or_funnel`). Among the remaining rows for `(delivery_id, event)` in `outcome_reports` (or all visible rows for `(delivery_id, metric)` in `secondary_reports`), select the **single latest row ordered by `(reported_on DESC, report_id DESC)`**. Never fall back to an earlier settled row if a newer qualifying/review row is `NULL`/pending (`pending_review`, `VIS-04`) or `partial_window`. If **all** visible `outcome_reports` rows for `(delivery_id, event)` are excluded as non-qualifying operational/dashboard/provisional exports, mark the primary metric `unavailable` and add an ambiguity.
- **Tables Read:** `outcome_reports` (`report_id`, `delivery_id`, `event`, `stage`, `count`, `reported_on`, `measurement_definition`), `secondary_reports` (`report_id`, `delivery_id`, `metric`, `numerator`, `reported_on`).
- **Confidence:** `proven by samples` / `inferred` (verified 0 same-day `reported_on` ties across both tables; resolves `case_164` and `case_323` where an operational dashboard export had a newer `reported_on` than the signed seven-day reconciliation).
- **Example Case:**
  - *Pending-then-settled:* `delivery_04` (`case_01`, `as_of = 2026-06-05`) has `secondary-report_04` (`NULL`, `2026-06-05`) visible and `secondary-report_05` (`0`, `2026-06-08`) hidden → selects `secondary-report_04` (`pending`); `delivery_1003` (`case_253`, `as_of = 2026-12-16`) has `outcome-report_2065` (`NULL`, `2026-12-13`) and `outcome-report_2066` (`22`, `2026-12-16`) → selects `outcome-report_2066` (`22`, `confirmed`).
  - *Operational export excluded before latest selection:* `delivery_923` (`case_164`, `as_of = 2026-01-29`) has `outcome-report_1879` (`23`, `2026-01-26`, signed seven-day reconciliation), `outcome-report_5212` (`27`, `2026-01-29`, `"Operational dashboard export..."`), and `outcome-report_1882` (`13`, `2026-01-30`, hidden) → `outcome-report_5212` is excluded first, selecting `outcome-report_1879` (`23`).
  - *Settled-then-settled (revision):* `delivery_1108` (`case_380`, `as_of = 2026-12-11`) has `secondary-report_2515` (`107`, `2026-12-07`) and `secondary-report_2514` (`98`, `2026-12-10`) → selects `98`.
  - *Settled-pending-settled:* `delivery_947` (`case_189`, `as_of = 2026-11-13`) has `secondary-report_2518` (`85`, `2026-11-09`), `secondary-report_2517` (`NULL`, `2026-11-12`, `settles_on = 2026-11-18`), and `secondary-report_2519` (`85`, `2026-11-18`, hidden) → selects `secondary-report_2517` (`pending`).

#### `VIS-04` · Unsettled Visible Records
- **Statement:** A selected report row with `reported_on <= as_of` is **unsettled (`pending`)** if its value is `NULL` (`outcome_reports.count IS NULL` or `secondary_reports.numerator IS NULL`) **OR** `settles_on IS NOT NULL AND settles_on > as_of`. Unsettled metrics cannot be used to qualify a candidate for funding today.
- **Tables Read:** `outcome_reports` (`count`, `settles_on`), `secondary_reports` (`numerator`, `denominator`, `settles_on`).
- **Confidence:** `proven by samples`
- **Example Case:** `case_01`, `delivery_04` (`scope_29`, `ad_12`): `secondary-report_04` has `reported_on = 2026-06-05 <= as_of`, `numerator = NULL`, `settles_on = 2026-06-08 > 2026-06-05` → `secondary.status = "pending"`, `meets_limit = null`, excluded from today's funding.

#### `VIS-05` · Active Limit Version Selection (`ad_limits`)
- **Statement:** When multiple rows exist in `ad_limits` for the same `(scope_id, ad_id)` matching `effective_on <= as_of AND reported_on <= as_of`, select the **latest row ordered by `(effective_on DESC, reported_on DESC, limit_id DESC)`**. Ignore rows where `effective_on > as_of` even if `reported_on <= as_of`.
- **Tables Read:** `ad_limits` (`limit_id`, `scope_id`, `ad_id`, `effective_on`, `reported_on`, `max_spend_usd`, `remaining_capacity`, `reason`).
- **Confidence:** `inferred` (verified across 194 multi-row pairs; 68 cases have future `"Next release..."` rows with `reported_on <= as_of` and `effective_on > as_of`).
- **Example Case:** `case_82` (`as_of = 2026-10-06`, `scope_1381`, `ad_135`): `ad-limit_489` (`$84`, `2026-09-29`), `ad-limit_490` (`$72`, `2026-10-05`), and `ad-limit_492` (`$125`, `effective_on = 2026-10-10 > as_of`, `reported_on = 2026-10-06`) → `ad-limit_490` (`$72`) governs.

---

### B. Eligibility and Caps

#### `ELIG-01` · Client Eligible vs. Client Closed vs. Peer Scopes
- **Statement:** Classify every row in `case_scopes` into one of three distinct types:
  1. **Eligible client scope:** `case_id == request.case_id AND eligible == 1`. Only these scopes may receive budget allocations.
  2. **Closed/ineligible client scope:** `case_id == request.case_id AND eligible == 0` (`max_spend_usd` is `NULL`). Cannot be funded; may still be inspected for diagnostics or source attribution.
  3. **Peer scope:** `case_id IS NULL AND eligible IS NULL AND max_spend_usd IS NULL`. Used solely to link peer deliveries (`ads.ad_source == 'peer'`) for benchmark comparisons; **never** treat peer scopes as closed client markets and never fund them.
- **Tables Read:** `case_scopes` (`scope_id`, `case_id`, `eligible`, `max_spend_usd`), `ads` (`ad_id`, `ad_source`).
- **Confidence:** `proven by samples` (468 `eligible = 0` client rows and 45 `case_id IS NULL` peer rows verified).
- **Example Case:** `case_02` has eligible client scopes `scope_40` (Chicago, `eligible = 1, max_spend_usd = 77.0`) and `scope_54` (New York City, `eligible = 1, max_spend_usd = 77.0`), plus closed client scopes `scope_35` (`eligible = 0`) and `scope_64` (`eligible = 0`). Contrast `case_72`, where `delivery_1984` (`ad_91`, `ad_source = 'peer'`) links to `scope_1096` (`case_id = NULL, eligible = NULL, max_spend_usd = NULL`).

#### `ELIG-02` · Client Ad Ownership Check
- **Statement:** Only ads with `ads.ad_source == 'campaign'` (or belonging to the case's client deliveries in eligible client scopes) are eligible for funding. Peer ads (`ad_source == 'peer'`) are never funded.
- **Tables Read:** `ads` (`ad_id`, `campaign_id`, `ad_source`), `delivery_report` (`scope_id`, `ad_id`).
- **Confidence:** `proven by samples`
- **Example Case:** `case_72` (`campaign_19`, Flipkart) has peer ads `ad_88`, `ad_91` (`ad_source = 'peer'`, Meesho) which are benchmark-only, while `ad_85..ad_90`, `ad_171..ad_217` have `ad_source = 'campaign'`.

#### `ELIG-03` · Shared Scope Pool (`case_scopes.max_spend_usd`)
- **Statement:** `case_scopes.max_spend_usd` is a **shared spend pool across all ads funded within that `scope_id`**, not a per-ad allowance. Total allocations assigned to `scope_id` must satisfy $\sum_{a} \text{alloc}(s, a) \le \text{scope.max\_spend\_usd}$.
- **Tables Read:** `case_scopes` (`scope_id`, `max_spend_usd`).
- **Confidence:** `proven by samples`
- **Example Case:** `case_16`: `scope_93` (London) has `max_spend_usd = 75.0`. `ad_69` takes its `$30` ad limit (`30 <= 75`), leaving `$45` in `scope_93` for `ad_70` (`30 + 45 = 75`).

#### `ELIG-04` · Zero Caps & Null Caps
- **Statement:**
  - If an eligible scope (`eligible == 1`) has `case_scopes.max_spend_usd == 0.0`, its spend capacity is `$0` (cannot be funded).
  - If an eligible scope (`eligible == 1`) has `case_scopes.max_spend_usd IS NULL`, it has **no scope-level cap** (effective scope ceiling is the request budget; active `ad_limits` and any shared ad-group cap `ELIG-08` still apply). Closed/ineligible scopes (`eligible == 0`) remain ineligible regardless of `max_spend_usd`.
  - If an active `ad_limits` row for `(scope_id, ad_id)` has `max_spend_usd == 0` (or `remaining_capacity == 0`), that `(scope_id, ad_id)` pair cannot be funded (`$0` cap).
  - If **no** active `ad_limits` row exists for `(scope_id, ad_id)`, the ad has no per-ad cap and is bounded only by the scope pool (if non-null) and remaining request budget.
- **Tables Read:** `case_scopes` (`eligible`, `max_spend_usd`), `ad_limits` (`max_spend_usd`, `remaining_capacity`).
- **Confidence:** `proven by samples` (`max_spend_usd == 0.0` in `case_04`; `ad_limits` `IS NULL` in `case_01`) + `inferred` (`80` `eligible = 1, max_spend_usd IS NULL` scopes across `73` cases in `marketing_requests.csv` such as `case_38` and `case_63`).
- **Example Case:** `case_04` has `scope_103` (Boston, `eligible = 1, max_spend_usd = 0.0`) → `$0` funded; `case_38` has `scope_329` (London, `eligible = 1, max_spend_usd = NULL`) → uncapped at scope level, bounded by `$145` budget; `case_01` has no `ad_limits` row for `(scope_29, ad_13)`, so `ad_13` uses the full `$110` `scope_29` cap.

#### `ELIG-05` · `remaining_capacity` Semantics
- **Statement:** In `ad_limits`, a positive `remaining_capacity` value (e.g., `12`) represents **remaining unit/order capacity**, not a USD spend cap, and does not override `max_spend_usd`. When `remaining_capacity == 0`, it always coincides with `max_spend_usd == 0.0` (`$0` allocation).
- **Tables Read:** `ad_limits` (`max_spend_usd`, `remaining_capacity`).
- **Confidence:** `proven by samples` (18 non-null rows total: 1 positive in `case_01`, 17 zeros paired with `max_spend_usd = 0.0`).
- **Example Case:** `case_01`: `ad-limit_01` (`scope_110`, `ad_12`) has `max_spend_usd = 55.0` and `remaining_capacity = 12` → `sample_output.csv` allocates `$55`.

---

### C. Metrics

#### `MET-01` · Primary Metric Formulas (`cost_per_outcome`, `max_confirmed_outcomes`, `net_value`)
- **Statement:** For a candidate `(scope_id, ad_id)` with visible spend $S > 0$ (`delivery_report.spend_usd`) and confirmed qualifying outcomes $O$ (`outcome_reports.count` where `event == request.success_event` and `stage == 'outcome'`):
  1. **`cost_per_outcome`** (`unit: "USD"`, lower is better):
     $$\text{primary.value} = \text{round}\!\left(\frac{S}{O}, 2\right) \quad \text{if } O > 0 \text{ (else `unavailable`, value `null`)}$$
  2. **`max_confirmed_outcomes`** (`unit: "count"` or `"outcomes"` — report raw confirmed count $O$ in `decision_metrics_json` if confirmed, or projected integer count in block mode; rank by `ALLOC-02` / `ALLOC-03`):
     $$\text{primary.value} = O$$
  3. **`net_value`** (`unit: "USD"`, higher is better): Let $V$ be the per-outcome gross value (`request.outcome_value_usd` if present, else active `ad_limits.reason` / `hidden_per_ad_values` contribution term) and let $I$ be `request.incentive_cost_usd` (`0` if blank; subtracted per outcome unless the signed contribution already reflects offer credits per `MET-07`):
     $$\text{primary.value} = \text{round}\!\big(O \times (V - I) - S,\ 2\big)$$
- **Tables Read:** `marketing_requests.csv` (`objective`, `success_event`, `outcome_value_usd`, `incentive_cost_usd`), `delivery_report.spend_usd`, `outcome_reports` (`event`, `stage`, `count`), `ad_limits.reason`.
- **Confidence:** `proven by samples` (formula for `cost_per_outcome`, `max_confirmed_outcomes`, and `outcome_value_usd` in `net_value`); `stated in the question text` (incentive subtraction in `case_59`, `case_145`, `case_470`).
- **Example Case:** `case_12` (`net_value`, `outcome_value_usd = 26.0`, `incentive_cost_usd = blank`): `ad_53@scope_46` has $O = 16, S = 73.0 \implies 16 \times 26 - 73 = \$343.0$; `ad_53@scope_101` has $O = 15, S = 61.0 \implies 15 \times 26 - 61 = \$329.0$.

#### `MET-02` · Secondary Metric Formula & Limit Check
- **Statement:** For a candidate `(scope_id, ad_id)` with visible settled `secondary_reports` numerator $N$ and denominator $D > 0$ (matching `metric == request.secondary_metric`):
  $$\text{secondary.value} = \text{round}\!\left(\frac{N}{D} \times 100,\ 2\right)$$
  Evaluate `meets_limit` against `L = request.secondary_limit_pct` using `request.secondary_operator`:
  - If `operator == "<="`: `meets_limit = (raw_pct <= L)` (use exact unrounded ratio $100 \cdot N / D$ to avoid boundary rounding flips).
  - If `operator == ">="`: `meets_limit = (raw_pct >= L)`.
  - If `secondary.status != "confirmed"`, set `secondary.value = null` and `meets_limit = null` (unless conditional uncertainty/audit rules `EXT-14` explicitly establish pass/fail).
- **Tables Read:** `marketing_requests.csv` (`secondary_metric`, `secondary_operator`, `secondary_limit_pct`), `secondary_reports` (`metric`, `numerator`, `denominator`).
- **Confidence:** `proven by samples`
- **Example Case:** `case_01` (`seven_day_uninstall_rate <= 10.0`): `ad_13@scope_29` has `1 / 30` → `value = 3.33`, `meets_limit = true`. `case_11` (`ai_factory_guide_delivery_success_rate >= 92`): `ad_47@scope_17` has `93.75 >= 92` → `meets_limit = true`.

#### `MET-03` · Metric Status Taxonomy (`confirmed`, `pending`, `unavailable`, `partial_window`, `projected`)
- **Statement:** Every `primary` and `secondary` object in `decision_metrics_json` must carry one of these five exact statuses:
  1. **`confirmed`**: Latest visible report (`reported_on <= as_of`) is non-null, `settles_on` is `NULL` or `<= as_of`, denominator/outcome preconditions hold (`D > 0`; and `O > 0` for `cost_per_outcome`), and `measurement_definition` does not indicate a partial export or open review.
  2. **`pending`**: Report exists with `reported_on <= as_of`, and either `count`/`numerator` is `NULL` or `settles_on > as_of` (including `settled-pending-settled` re-opened rows like `delivery_947`), or `measurement_definition` states reconciliation/review is still open/pending.
  3. **`unavailable`**: No visible report exists at `as_of` (including when `VIS-03` excludes all visible outcome rows as non-qualifying exports), **or** denominator $D == 0$, **or** `objective == 'cost_per_outcome'` with confirmed outcome count $O == 0$ (division by zero — report `spend_usd` and `qualifying_outcomes = 0`, `primary.value = null`).
  4. **`partial_window`**: Visible report's `measurement_definition` explicitly flags an incomplete/partial export window (e.g., `"The final day is a partial export"`, `"covers one complete day and only the first six hours"`, `"The final day is incomplete"`). Note: shorter complete cohorts (e.g., `window_days = 3` vs `7` across different cases) are `confirmed`, **not** `partial_window`.
  5. **`projected`**: Value is derived from a forecast / linear scaling calculation (`EXT-03`) rather than directly measured settled outcomes.
- **Tables Read:** `outcome_reports` (`count`, `reported_on`, `settles_on`, `measurement_definition`), `secondary_reports` (`numerator`, `denominator`, `window_days`, `reported_on`, `settles_on`), `campaign_briefs/*.md` (zero-outcome rule in `att.md`).
- **Confidence:** `proven by samples` (`confirmed`, `pending`), `inferred` (`unavailable` on missing/zero reports, `partial_window` from `measurement_definition`, `projected` from block questions & `output_json.md`).
- **Example Case:** `case_55` (`outcome-report_1661`, `count = 0`, `cost_per_outcome`) → `primary.status = "unavailable"`, `value = null`; `case_99` (`delivery_2004`, `"The final day is a partial export"`) → `partial_window`; `case_01` (`delivery_04`) → `secondary.status = "pending"`.

#### `MET-04` · Multi-Secondary Requirement Enforcement
- **Statement:** A funded placement must meet **every** secondary requirement stated by `marketing_requests.csv` (`secondary_metric`, `secondary_operator`, `secondary_limit_pct`) **or** by `question` (e.g., two separate floors/ceilings across distinct metrics as in `case_382`/`case_429`, or an additional per-market cap alongside a rollout cap as in `case_442` / `ELIG-10`).
  - Evaluate every required metric using exact rational arithmetic (`Fraction`: $100 \cdot N / D$ compared against `limit_pct`) without float rounding before comparison (`MET-02`).
  - If any required secondary metric is missing (`unavailable`) or `pending` at `as_of`, the placement is unconfirmed (`meets_limit` unconfirmed) and cannot be funded (`ALLOC-01`).
  - A zero-limit secondary requirement (e.g., *"Require zero live-mode misroutes"* → `<= 0%` or `== 0%`) with `denominator == 0` is **`unavailable`**, **never** a pass.
- **Tables Read:** `marketing_requests.csv` (`secondary_*`, `question`), `secondary_reports` (`metric`, `numerator`, `denominator`, `reported_on`, `settles_on`).
- **Confidence:** `stated in the question text` (`case_382`, `case_429`, `case_442`).
- **Example Case:** `case_382` requires `first_attempt_assigned_test_link_share >= 95%` **and** `live_mode_misrouting_rate <= 0%` separately: `ad_107` passes both (`95/100 = 95% >= 95%` and `0/376 = 0% <= 0%`), while `ad_108` fails the first-attempt floor (`91/100 = 91% < 95%`) despite `0/609` misroutes.

---

### D. Pooling

#### `POOL-01` · Pooling Multiple Deliveries for the Same `(scope_id, ad_id)` or `ab_tests` Arm
- **Statement:** When an `(scope_id, ad_id)` pair or an `ab_tests` arm has multiple visible deliveries (`delivery_date <= as_of`):
  - **Safe to pool** if **all** deliveries share the same `event` and compatible `measurement_definition` (`confirmed_outcome` — a `measurement_definition` string difference alone, such as empty/`NULL` vs. a signed return-reconciliation note, on a deduplicated randomized arm must **not** block pooling, e.g. `case_161`) **AND** either:
    - **(a)** `ab_tests.assignment_method` explicitly confirms disjoint/deduplicated subjects (e.g., *"independent post-flight roster reconciliation found one eligible assignment per subject across both arms"* / *"assignment roster passed deduplication and no replacements joined it"*), **or**
    - **(b)** the deliveries are same-scope deliveries belonging to the same randomized `ab_tests` arm `(comparison_id, arm_id)` and **no** contamination, overlap, replenishment, open publisher check, or open deduplication language exists in `ab_tests.assignment_method` or `outcome_reports.measurement_definition`.
    When safe, **sum** `spend_usd`, `count`, `numerator`, and `denominator` across deliveries before computing ratios.
  - **Prohibited from pooling** if `ab_tests.assignment_method` or `outcome_reports.measurement_definition` indicates contamination, overlap, non-comparable replenishment, or an **open publisher check or open deduplication/reconciliation** at the cutoff (e.g., *"automatic audience expansion replenished..."*, *"contains repeat shoppers..."*, *"unlinked roster..."*, *"legacy CRM household mapping"*, *"publisher check ... is still open"*, *"Migration reconciliation pending"* as in `case_58`), **or** if `measurement_definition` differs materially across incompatible categories, **or** if multi-delivery `(scope_id, ad_id)` pairs have no `ab_tests` confirmation. Do **not** pool prohibited deliveries and do **not** add a "keep only the initial delivery" fallback; report the flaw in `comparisons_json`/ambiguities and evaluate only uncontaminated/clean candidates (or abstain per `ABST-01` if no clean candidate remains).
- **Tables Read:** `delivery_report`, `ab_tests` (`comparison_id`, `arm_id`, `delivery_id`, `assignment_method`, `reported_on`), `outcome_reports.measurement_definition`.
- **Confidence:** `inferred` (verified across all 10 multi-delivery `(scope_id, ad_id)` pairs and 14 multi-delivery `ab_tests` arms; resolves `case_58`, `case_161`, `case_638`, and `case_639`).
- **Example Case:** `case_412` (`ab-test_412`, `arm_02`, `delivery_536` + `delivery_537`) satisfies clause (a) → pool (`$880.16`, `192` outcomes). `case_161` (`ab-test_161`, `arm_02`, `delivery_648` + `delivery_649`, `[NULL, "Signed return reconciliation..."]`) pools cleanly (`$638.85`, `113` outcomes). `case_638` (`ab-test_638`, `arm_02`, `delivery_2469` + `delivery_2470`) satisfies clause (b) → pool (`$115.62`, `27` outcomes). Contrast `case_58` (`"publisher check ... is still open"`, `"Migration reconciliation pending"`) and `case_219` (`"automatic audience expansion replenished"`) → do **not** pool.

---

### E. Allocation

#### `ALLOC-01` · Candidate Qualification Gate
- **Statement:** A candidate `(scope_id, ad_id)` is **eligible for funding today** if and only if all of the following hold:
  1. `scope` is an eligible client scope (`ELIG-01`) with `scope.max_spend_usd > 0`, and is not excluded by `question_exclusions` (`EXT-09`).
  2. `ad` is a client campaign ad (`ELIG-02`) and active `ad_limits` (if any) allows `> 0` spend (`ELIG-04`).
  3. Primary metric is `confirmed` (or `projected` in active block mode `ALLOC-07`), and for `net_value` its per-dollar / total contribution is strictly positive (`> 0`).
  4. Every secondary requirement (`MET-02`, `MET-04`, `ELIG-10`) is `confirmed` and passes its threshold (`meets_limit == true`, including any stricter question-level guardrail from `PREC-01`).
  5. All conditional gates (`ELIG-09` minimum confirmed outcomes, `ELIG-11` placement creative approval, `EXT-14` worst-case bound) pass.
- **Tables Read:** `case_scopes`, `ad_limits`, `ads`, `outcome_reports`, `secondary_reports`.
- **Confidence:** `proven by samples`
- **Example Case:** `case_01` has 4 candidate `(scope_id, ad_id)` pairs: `ad_13@scope_110` fails secondary (`12% > 10%`), `ad_12@scope_29` is `pending` secondary (`null`), leaving only `ad_13@scope_29` and `ad_12@scope_110` eligible for funding.

#### `ALLOC-02` · Per-Dollar Ranking Criterion (Standard Divisible Mode)
- **Statement:** Across all eligible passing candidates `(scope_id, ad_id)` (even across different scopes), rank candidates in strictly descending order of **marginal return per dollar**:
  - For `cost_per_outcome`: sort by `spend_usd / qualifying_outcomes` **ascending** (equivalently `qualifying_outcomes / spend_usd` descending).
  - For `max_confirmed_outcomes`: sort by `qualifying_outcomes / spend_usd` **descending**.
  - For `net_value`: sort by `net_value / spend_usd` **descending** (not total unnormalized `net_value`!).
- **Tables Read:** `marketing_requests.objective`, `delivery_report.spend_usd`, `outcome_reports.count`.
- **Confidence:** `proven by samples` (`case_12` proves per-dollar `net_value / spend_usd` ranking over raw `net_value`).
- **Example Case:** `case_12` (`net_value`, `budget = $125`): `ad_53@scope_46` has higher raw net value (`$343` on `$73` spend = `$4.70/$`), while `ad_53@scope_101` has `$329` on `$61` spend = **`$5.39/$`**. `sample_output.csv` funds `scope_101` first for its full `$75` cap, then puts the remaining `$50` into `scope_46`.

#### `ALLOC-03` · Fixed Deterministic Tie-Break Order
- **Statement:** When two passing candidates have an identical primary per-dollar score (to full float precision / `1e-9`), break ties deterministically in this exact order:
  1. **Better secondary limit margin** (for `<=`, lower `secondary_pct`; for `>=`, higher `secondary_pct`).
  2. **Higher confirmed qualifying outcomes** $O$ descending.
  3. **Higher historical spend** $S$ descending (larger sample).
  4. **Lexicographically smaller `(scope_id, ad_variant_id)`** ascending.
- **Tables Read:** Computed primary score, `secondary_reports`, `outcome_reports`, `delivery_report`, `case_scopes.scope_id`, `ads.ad_id`.
- **Confidence:** `inferred` (32 tie cases exist in the 500-case dataset, e.g. `case_61`, `case_64`, `case_75`; 0 in `sample_output.csv`; secondary margin breaks ties cleanly in `case_61`).
- **Example Case:** `case_61` (`cost_per_outcome`, `scope_1087`): `ad_63` and `ad_64` both have `78` outcomes on `$635.16` spend (`$8.143/outcome`). `ad_63` has `1.67%` secondary failure rate vs. `ad_64`'s `2.27%` (`<=` operator) → `ad_63` ranks first.

#### `ALLOC-04` · Greedy Filling Order & Cap Tracking
- **Statement:** Initialize `remaining_budget = request.budget_usd`, `scope_remaining[s] = scope.max_spend_usd`, and `ad_remaining[s, a] = active_ad_limit.max_spend_usd` (or `inf` if none), plus any shared ad-group cap (`ELIG-08`). Iterate through ranked candidates `(s, a)` in order:
  $$\text{alloc} = \min(\text{remaining\_budget},\ \text{scope\_remaining}[s],\ \text{ad\_remaining}[s, a],\ \text{group\_remaining})$$
  If $\text{alloc} > 0$, emit `{"ad_variant_id": a, "scope": {"scope_id": s}, "allocation_usd": alloc}` and deduct `alloc` from `remaining_budget`, `scope_remaining[s]`, `ad_remaining[s, a]`, and `group_remaining`. Stop when `remaining_budget == 0` or all candidates are processed.
- **Tables Read:** `marketing_requests.budget_usd`, `case_scopes.max_spend_usd`, `ad_limits.max_spend_usd`.
- **Confidence:** `proven by samples` (0 passing candidates left unfunded when budget and caps remain across all 37 sample cases).
- **Example Case:** `case_26` (`budget = $162`): `ad_120@scope_70` (capped at `$25`) gets `$25`, `ad_120@scope_113` (capped at `$87`) gets `$87`, and `ad_117@scope_70` (scope pool `$105 - $25 = $80` remaining) receives the remaining `$50` (`162 - 25 - 87 = 50`).

#### `ALLOC-05` · Leftover Budget (`unallocated_budget_usd`)
- **Statement:** Compute `unallocated_budget_usd = request.budget_usd - sum(allocation_usd)`. Never deduct proposed future test costs from `unallocated_budget_usd`; proposed tests are evaluated against `available_for_test_usd = unallocated_budget_usd`.
- **Tables Read:** `marketing_requests.budget_usd`, `allocations_json`.
- **Confidence:** `proven by samples`
- **Example Case:** `case_636`: `budget = 150`, rollout `ad_139@scope_327` capped at `$90` (`ad-limit_69`) → `unallocated_budget_usd = 60` (`available_for_test_usd = 60`, even though the proposed test costs `$50`).

#### `ALLOC-06` · Fund Nothing (`allocations_json = []`)
- **Statement:** Emit `allocations_json = []` and `unallocated_budget_usd = request.budget_usd` whenever: (a) `request.budget_usd == 0`, (b) zero candidates pass `ALLOC-01`, (c) in block mode no eligible block yields positive `net_value` (or fits remaining budget/caps), or (d) an abstention condition in `ABST-01` triggers.
- **Tables Read:** `marketing_requests.budget_usd`, candidate evaluations.
- **Confidence:** `proven by samples` (`case_34` has `budget_usd = 0`) and `stated in the question text` (`case_282`, `case_470`).
- **Example Case:** `case_34` (`budget_usd = 0`) → `allocations_json = []`, `unallocated_budget_usd = 0`.

---

### H. Precedence

#### `PREC-01` · Source Hierarchy & More-Restrictive-Wins Rule
- **Statement:** Resolve conflicts across data sources using this strict hierarchy and asymmetry rule:
  1. **`marketing_requests.csv` overrides `campaign_briefs/*.md`** for request `budget_usd` (remaining slice vs. total campaign budget), `as_of`, `decision_deadline`, `objective`, `success_event`, `outcome_value_usd`, `incentive_cost_usd`, and `secondary_*` guardrails. Use `campaign_briefs/*.md` only for qualitative background and rule context.
  2. **The `question` can narrow options, never widen them:** `question` may close/exclude a scope or ad (`EXT-09`), add a minimum outcome threshold (`ELIG-09`), add a stricter secondary cap (`ELIG-10`, `MET-04`), add a shared ad-group cap (`ELIG-08`), or require placement creative compliance (`ELIG-11`). `question` can **never** increase a DB `max_spend_usd`, flip `eligible = 0` to `1`, or relax `secondary_limit_pct`.
  3. **Conflict rule:** Whenever `question`, `marketing_requests.csv`, `case_scopes`, `ad_limits`, or `campaign_briefs/*.md` disagree on a cap, eligibility, or threshold, **apply the more restrictive constraint**.
- **Tables Read:** `marketing_requests.csv`, `campaign_briefs/*.md`, `case_scopes`, `ad_limits`.
- **Confidence:** `proven by samples` (brief-vs-request budget/objective overrides) + `stated in the question text` (`case_04` closure, `case_82` shared cap, `case_442` extra 12% cap).
- **Example Case:** `case_59`: `chagee.md` brief lists `Total budget USD 560` and `Primary metric: Cost per fulfilled order`, whereas `marketing_requests.csv` specifies `budget_usd = 135`, `objective = net_value`, and `incentive_cost_usd = 0.55` → `marketing_requests.csv` governs. In `case_82`, individual `ad_limits` sum to `$72 + $53 = $125`, while `question` specifies a shared cap of `$110` → `$110` binds the combined pair.

---

### I. Abstention Policy

#### `ABST-01` · Winner-Flip Abstention vs. Stricter-Reading Continuation
- **Statement:** Distinguish two conflict outcomes when a database cross-check fails, two sources disagree, or an unknown/unrecognized template appears:
  1. **Abstain (Fund Nothing):** Emit `allocations_json = []` and `unallocated_budget_usd = budget_usd` when: (a) resolving a DB/source disagreement *changes which placement/ad wins* (or makes the sole winning placement's eligibility/pass status indeterminate), (b) an unknown/unrecognized template appears in `ALLOC-07` block mode where the choice between block options depends on the unresolved sentence, or (c) all valid candidates fail under `ALLOC-06`. Document the exact conflicting/unresolved records in `evidence_refs_json` and `rationale`.
  2. **Proceed with Stricter Reading:** For unknown templates outside block-choice indeterminacy, or when a disagreement does **not** change which placement wins (e.g., only affects a losing variant, or narrows a cap on the same undisputed winner), **follow the database**, enforce the **stricter constraint** (`PREC-01`), fund the undisputed winner up to that stricter cap, and **explicitly flag the discrepancy/unknown template in `rationale` and `ambiguities`**.
- **Tables Read:** Cross-checked switch payload, `case_scopes`, `ad_limits`, `outcome_reports`, `secondary_reports`.
- **Confidence:** `inferred` (policy established from challenge specification and deterministic safety principles).
- **Example Case:** If `question` says `"Boston is closed"` (`case_04`) while `case_scopes` has `scope_103` (`Boston, max_spend_usd = 0.0`), both agree Boston gets `$0` and Seattle `ad_16` wins — proceed with Seattle. Conversely, if a question-stated creative exclusion or conflicting limit flips whether `ad_A` or `ad_B` is eligible to lead and the DB/media evidence cannot verify compliance, abstain (`allocations_json = []`) and cite both records.

---

### G. Output Assembly

#### `OUT-01` · CSV Columns & Empty/Zero/Null Conventions
- **Statement:** Write `output.csv` at repository root with exact columns:
  `case_id,allocations_json,unallocated_budget_usd,decision_metrics_json,creative_recommendations_json,comparisons_json,evidence_refs_json,rationale`
  Every `*_json` column must be a valid JSON array (`[]` when empty). Use `0` for measured zero and `null` for pending/undefined values.
- **Tables Read:** `dataset/output.csv`, `dataset/output_json.md`.
- **Confidence:** `proven by samples`
- **Example Case:** `case_34`: `allocations_json = []`, `unallocated_budget_usd = 0`.

#### `OUT-02` · `decision_metrics_json` Fields & Scope Inclusion
- **Statement:** Include all candidate `(ad_variant_id, scope_id)` pairs in eligible client scopes (or evaluated placements that affect the decision). Required keys per object: `ad_variant_id`, `scope: {"scope_id": ...}`, `primary: {name, value, unit, status}`, `secondary: {name, value, unit, status, operator, limit, meets_limit}`. Include `spend_usd` and `qualifying_outcomes` on the outer object (present in 266/270 sample rows), and include `secondary.numerator` and `secondary.denominator` when counts clarify a rate or test. Round all floating-point metric values with `round(val, 2)`.
  - **Block / Projection Mode Convention (`ALLOC-07` / `EXT-03`):** When `block_mode` + `projection_needed` are active, report the **projected block-level decision values** in `decision_metrics_json` (`primary.status = "projected"`, `primary.value = projected_net_value` or `projected_outcomes`, outer `spend_usd = block_price`, `qualifying_outcomes = projected_outcomes`), and cite the underlying historical `delivery_XX` spend and `outcome-report_XX` count in `evidence_refs_json` and `rationale`.
  - **Bundle Mode Convention (`ALLOC-08`):** When `bundle_mode` is active, report each **funded leg's projected spend and projected outcomes** in `decision_metrics_json` (`primary.status = "projected"`, `primary.value = projected_outcomes` or `projected_net_value`, outer `spend_usd = leg_spend_usd`, `qualifying_outcomes = leg_projected_outcomes`; `case_293`, `case_442`).
- **Tables Read:** `dataset/output_json.md`, `dataset/sample_output.csv`.
- **Confidence:** `proven by samples`
- **Example Case:** `case_636`: reports `spend_usd: 80`, `qualifying_outcomes: 19`, `primary.value: 4.21`, and `secondary: {value: 5.0, numerator: 1, denominator: 20, status: "confirmed", limit: 6, operator: "<=", meets_limit: true}`.

#### `OUT-03` · `creative_recommendations_json`, `comparisons_json`, `evidence_refs_json`, and `rationale`
- **Statement:**
  - `creative_recommendations_json`: objects with `ad_variant_id` (`null` if brand-new brief), `element`, `proposed_change`, plus `reference`, `reason`, `source_id` when citing copy, image detail, or video timestamp (`MM:SS–MM:SS`).
  - `comparisons_json`: objects with `status` (`"analyzed"` or `"proposed"`), `comparison_id` (record ID or `null`), `arms` (list of strings), `varied` (list of strings), `held_fixed` (list of strings); `"analyzed"` includes `finding`; `"proposed"` includes `decision_rule` plus `estimated_cost_usd`, `available_for_test_usd`, `fits_budget`, and `fits_deadline` when triggered by `EXT-04` / `EXT-05`.
  - `evidence_refs_json`: objects `{"source_id": "<id>", "detail": "<claim supported>"}` using exact dataset IDs: `case_XX`, `scope_XX`, `ad_XX`, `delivery_XX`, `outcome-report_XX`, `secondary-report_XX`, `ad-limit_XX`, `ab-test_XX`, `video-segment_XX`, or campaign brief filename.
  - `rationale`: concise narrative stating the allocation decision, why losing/pending/ineligible options were excluded, and all requested analytical extras (`EXT-01`..`EXT-14`).
- **Tables Read:** `dataset/output_json.md`, `dataset/sample_output.csv`.
- **Confidence:** `proven by samples`
- **Example Case:** `case_01` includes both an `"analyzed"` object (`ab-test_01`) and a `"proposed"` object (`comparison_id: null`) in `comparisons_json`, plus `creative_recommendations_json` citing `video-segment_02` (`00:03–00:04`).

---

## Part 2 — Conditional Rules (Switch-Activated)

### Conditional Eligibility & Caps (Section B Extensions)

#### `ELIG-08` · Question-Stated Shared Ad-Group Cap (`shared_ad_group_cap`)
- **Statement:** When the question states a shared cap covering a set of ads $G$ with effective date $d \le \text{as\_of}$ and amount $C$, take the latest published cap with $d \le \text{as\_of}$ and enforce $\sum_{a \in G} \text{alloc}(\cdot, a) \le C$ alongside all individual scope and ad caps (`PREC-01`).
- **Tables Read:** `marketing_requests.question`, `case_scopes.max_spend_usd`, `ad_limits.max_spend_usd`.
- **Confidence:** `stated in the question text`
- **Example Case:** `case_82` (`as_of = 2026-10-06`): `"The shared cap covers ad_135 and ad_136 together. The shared cap published and effective on 2026-09-29 was $133. The shared cap published and effective on 2026-10-05 is $110."` → combined spend across `ad_135` (`ad-limit_490: $72`) and `ad_136` (`ad-limit_491: $53`) is capped at `$110`.

#### `ELIG-09` · Minimum Confirmed Outcome Threshold (`min_confirmed_outcomes`)
- **Statement:** When the question specifies a minimum confirmed outcome count $K$ (e.g., *"Require at least $K$ confirmed outcomes before funding an unproven option"*), disqualify any candidate with $O < K$ from funding (`ALLOC-01`).
- **Tables Read:** `marketing_requests.question`, `outcome_reports.count`.
- **Confidence:** `stated in the question text`
- **Example Case:** `case_43` requires at least `9` confirmed outcomes; `ad_42@scope_333` has `11 >= 9` and passes, while `ad_41@scope_333` has pending outcome (`outcome-report_1642: NULL`) at `as_of`.

#### `ELIG-10` · Additional or Stricter Secondary Limit (`extra_secondary_cap`)
- **Statement:** When the question adds a secondary threshold (e.g., *"There is also a 12% uninstall cap in every funded market"*, *"The audited rate must be at least 82%"*, or *"Require zero live-mode misroutes in the separate live-mode routing review"*), enforce every CSV and question guardrail under `MET-04` and `PREC-01` (stricter wins; zero-denominator metrics are `unavailable`, never a pass).
- **Tables Read:** `marketing_requests.question`, `marketing_requests.csv` (`secondary_*`), `secondary_reports`.
- **Confidence:** `stated in the question text`
- **Example Case:** `case_442` applies `<= 10%` to the combined rollout **and** `<= 12%` to each funded market individually.

#### `ELIG-11` · Placement Creative Approval & Approved Crop Constraints (`placement_creative_approval`)
- **Statement:** Trigger `ELIG-11` whenever a **governing** active `ad_limits.reason` (`effective_on <= as_of AND reported_on <= as_of`, latest per `VIS-05`) or a `question` template implies a placement creative requirement (specific product/copy/CTA/PDF/cut/location/no-other-address/sound-off visual, or an approved crop such as *"display only the top 76% of the image"*). Do not trigger on generic spend-cap clearances that state no creative requirement. When triggered, inspect `ads.ad_copy`, `ads.cta`, and `media/` assets for every candidate ad, disqualify any ad whose copy/visual (after any explicitly approved crop) violates the rule, and document the inspection in `evidence_refs_json` and `creative_recommendations_json` (tracked in `code/elig11_cases.csv`).
- **Tables Read:** `marketing_requests.question`, `ad_limits` (`effective_on`, `reported_on`, `reason`), `ads` (`ad_copy`, `cta`, `media_path`), `media/*`.
- **Confidence:** `stated in the question text`
- **Example Case:** `case_638` requires confirmed Panchvati copy with an image showing Panchvati or no other store address, and approves cropping to the top 76% of the storefront image.

---

### Conditional Metrics & Allocation (Sections C & E Extensions)

#### `MET-07` · Hidden / Question-Stated Per-Ad Contribution Terms (`hidden_per_ad_values`)
- **Statement:** When `request.objective == 'net_value'` and `request.outcome_value_usd` is blank:
  - Read per-ad contribution $V_a$ from active `ad_limits.reason` (`effective_on <= as_of`, e.g., `case_59`: `ad_101: $9.20`, `ad_102: $6.30`) or from `question` (`case_36`: `$22` for `ad_09`, `$25` for `ad_11`).
  - Subtract `request.incentive_cost_usd` per qualifying outcome if stated separately (`V_a - I`); if the text states *"These amounts already reflect returns and offer credits"*, use $V_a$ directly ($I = 0$).
- **Tables Read:** `marketing_requests.csv` (`outcome_value_usd`, `incentive_cost_usd`, `question`), `ad_limits.reason`.
- **Confidence:** `stated in the question text`
- **Example Case:** `case_59`: `incentive_cost_usd = 0.55`, `ad-limit_737` (`ad_101`) gives `$9.20` before incentive → net contribution per qualifying order is `9.20 - 0.55 = $8.65`.

#### `ALLOC-07` · Indivisible Block Selection (`block_mode`)
- **Statement:** When `block_mode` is active (question specifies full-budget/indivisible bookings and *"at most one complete block"* / *"no partial blocks"*, corroborated by `ad_limits.reason` reservation text):
  1. Resolve block price $B$ in strict precedence order: **(1)** signed block amount parsed from active `ad_limits.reason`, **(2)** active `ad_limits.max_spend_usd`, **(3)** `request.budget_usd` fallback (log/flag any disagreement between (1) and (2)/(3)). Do **not** prorate or split blocks (`alloc = B` if `B <= min(budget_usd, scope.max_spend_usd)` and secondary limits pass, else ineligible).
  2. Evaluate each candidate block on **total projected outcome** (`EXT-03`) for `max_confirmed_outcomes` or **total projected net value** for `net_value`.
  3. Select the **single** passing block with the highest total projected outcomes (or highest strictly positive `> 0` projected `net_value`). If none has positive `net_value` (or none passes), fund nothing (`ALLOC-06`).
- **Tables Read:** `marketing_requests.question`, `ad_limits` (`max_spend_usd`, `reason`), `case_scopes.max_spend_usd`.
- **Confidence:** `stated in the question text`
- **Example Case:** `case_59` (`budget = $135`, `ad_101` & `ad_102` each `$135` full-budget reservations): `ad_101` (`floor(135 * 160 / 1024.2) = 21` projected orders, `21 * 8.65 - 135 = $46.65` net) vs. `ad_102` (`floor(135 * 220 / 1024.2) = 28` projected orders, `28 * (6.30 - 0.55) - 135 = $26.00` net) → select single block `ad_101` for `$135`.

#### `ALLOC-08` · Non-Proratable Discrete Bundles & Overlapping Options (`bundle_mode`)
- **Statement:** When the question gives explicit fixed non-proratable booking options with stated spend, outcomes, and projected secondary counts (including mutually exclusive overlapping bundles), enumerate all valid subsets of options such that: (a) no two selected options overlap, (b) each option is bought at most once, (c) total spend per scope and per ad satisfies `case_scopes.max_spend_usd` and active `ad_limits.max_spend_usd`, (d) total spend `<= budget_usd`, and (e) both combined rollout secondary rate and per-market secondary limits (`ELIG-10`) hold. Pick the valid subset maximizing total qualifying outcomes (or `net_value`).
- **Tables Read:** `marketing_requests.question`, `case_scopes.max_spend_usd`, `ad_limits.max_spend_usd`.
- **Confidence:** `stated in the question text`
- **Example Case:** `case_293` / `case_442` (`budget = $120`, three fixed options: Seattle standalone `$60`, Boston standalone `$60`, or non-overlapping Two-market bundle `$42 + $58 = $100` with `10 + 7 = 17` orders and `2 / 30 = 6.67% <= 10%` combined uninstalls).

---

### Conditional Extras (Section F)

#### `EXT-01` · Tolerance & Stress-Test Math (`tolerance_question`)
- **Statement:** Given a confirmed secondary report `(numerator N, denominator D)` and ceiling `L%` (`<=`):
  - **Max tolerable failures** (holding $D$ fixed): $N_{\max} = \lfloor \frac{L}{100} \cdot D \rfloor$; additional tolerable failures = $N_{\max} - N$.
  - **Stress-test rate (+k failures)** (holding $D$ fixed): $\text{rate}_{+k} = \text{round}\!\left(\frac{N + k}{D} \times 100,\ 2\right)$ and check $\text{rate}_{+k} \le L$.
  - **Margin cushion (percentage points)**: $\text{cushion} = \text{round}(L - \frac{N}{D} \times 100,\ 2)$ (or $\frac{N}{D} \times 100 - L$ for `>=`).
  - Report exact counts/rates in `rationale` and cite the `secondary-report_XX` in `evidence_refs_json`.
- **Tables Read:** `secondary_reports` (`numerator`, `denominator`), `marketing_requests.csv` (`secondary_limit_pct`, `secondary_operator`, `question`).
- **Confidence:** `proven by samples`
- **Example Case:** `case_08` (`ad_36@scope_119`, `L = 9%`, `N = 1, D = 16`): `1/16 = 6.25% <= 9%`; adding `+1` return gives `2/16 = 12.50% > 9%`. `case_21`: `5.88%` vs `10%` → `4.12` percentage points of room.

#### `EXT-02` · Pending Counterfactual Break-Even (`pending_counterfactual`)
- **Statement:** When the question asks whether a `pending` variant could beat the current winner if it settled/cleared the secondary limit, compare the pending variant's already-confirmed primary metric against the winning funded variant's primary metric, and state explicitly in `rationale` whether it can beat the winner or still trails even in the best case (or compute the break-even outcome/failure count needed).
- **Tables Read:** `outcome_reports`, `secondary_reports`, `delivery_report`.
- **Confidence:** `proven by samples`
- **Example Case:** `case_04`: `ad_16@scope_69` wins at `$3.94/order`; `ad_15@scope_69` has `pending` secondary (`null`) and confirmed `$5.85/order`, so even if its uninstall report clears the 14% limit tomorrow, it still loses to `ad_16` on cost per order.

#### `EXT-03` · Linear Scaling Projections (`projection_needed`)
- **Statement:** When projecting qualifying outcomes for a quoted budget/block price $B$ from historical delivery spend $S > 0$ and confirmed outcomes $O$:
  $$\text{projected\_outcomes} = \left\lfloor B \times \frac{O}{S} \right\rfloor$$
  Per `OUT-02`, report `primary.status = "projected"` in `decision_metrics_json` with `spend_usd = B`, `qualifying_outcomes = projected_outcomes`, and `primary.value = projected_net_value` (`projected_outcomes * (V - I) - B`) for `net_value` or `projected_outcomes` for `max_confirmed_outcomes`.
- **Tables Read:** `marketing_requests.question`, `delivery_report.spend_usd`, `outcome_reports.count`, `ad_limits.reason`.
- **Confidence:** `stated in the question text`
- **Example Case:** `case_59`: `ad_101` (`O = 160`, `S = 1024.2`, `B = 135`) → $\lfloor 135 \times 160 / 1024.2 \rfloor = \lfloor 21.089 \rfloor = 21$ projected orders.

#### `EXT-04` · Per-`$100` Normalized Metrics (`per_100_metric_requested`)
- **Statement:** When the question asks for outcomes per `$100` of spend, compute $\text{round}(100 \times O / S,\ 2)$ (or `100 * cta_clicks / playbacks_at_start` for video engagement rates) and report the comparison in `rationale` (keeping standard `primary.unit` in `decision_metrics_json`).
- **Tables Read:** `delivery_report.spend_usd`, `outcome_reports.count`, `video_segment_metrics` (`cta_clicks`, `playbacks_at_start`).
- **Confidence:** `proven by samples`
- **Example Case:** `case_05`: West Midlands `ad_21` yielded `41.51` claims per `$100` (`22 / 53 * 100`) vs. London `ad_23` at `28.57` (`22 / 77 * 100`). `case_34`: `29 / 549 * 100 = 5.28` clicks per `100` starts.

#### `EXT-05` · Proposed Test Costs, Fees, & Budget Fit (`test_requested_and_focus`, `test_prices_and_fees`)
- **Statement:** When a future A/B test is requested (`test_requested_and_focus`):
  - Populate a `"proposed"` entry in `comparisons_json` with `comparison_id: null`, explicit `arms`, `varied` (isolated to the requested focus), `held_fixed`, and `decision_rule` referencing both primary objective and secondary guardrail.
  - If prices/fees are stated in `question` or active `ad_limits.reason`:
    $$\text{estimated\_cost\_usd} = (\text{num\_arms} \times \text{arm\_cost\_usd}) + \text{one\_time\_fee\_usd}$$
    $$\text{available\_for\_test\_usd} = \text{unallocated\_budget\_usd}, \quad \text{fits\_budget} = (\text{available\_for\_test\_usd} \ge \text{estimated\_cost\_usd})$$
    Add `estimated_cost_usd`, `available_for_test_usd`, and `fits_budget` to the `"proposed"` comparison object.
- **Tables Read:** `marketing_requests.question`, `ad_limits.reason`, `unallocated_budget_usd`.
- **Confidence:** `proven by samples`
- **Example Case:** `case_636`: `2 * $25 = $50`, `available_for_test_usd = $60`, `fits_budget = true`. `case_88`: `2 * $22 + $6 setup = $50`.

#### `EXT-06` · Test Deadline & Settlement Timing (`test_deadline`)
- **Statement:** When the question gives a test deadline / review date $T_{\text{target}}$ (or relies on `decision_deadline`) and asks whether a test can settle in time:
  1. Extract `start_date` (default `as_of` if not stated), `delivery_days` (either stated directly or $\lceil \text{needed\_per\_arm} / \text{daily\_rate\_per\_arm} \rceil$), and `reporting_lag_days` from `question` and/or active `ad_limits.reason`. Also verify `needed_per_arm <= available_per_arm`.
  2. If `reporting_lag_days` is not explicitly stated, use `secondary_reports.window_days` from the database as the settlement window.
  3. Compute `result_date = start_date + delivery_days + review_days` (where `start_date` is day zero, matching `ad_limits.reason`), and set `fits_deadline = (result_date <= T_target) AND (needed_per_arm <= available_per_arm)` on the `"proposed"` entry in `comparisons_json`.
- **Tables Read:** `marketing_requests` (`as_of`, `decision_deadline`, `question`), `ad_limits.reason`, `secondary_reports.window_days`.
- **Confidence:** `stated in the question text` + `inferred` (`window_days` fallback when lag is not stated in text).
- **Example Case:** `case_426` (`ad-limit_25`): `start_date = 2026-12-11`, `needed = 19`, `available = 24`, `daily_rate = 21` → `delivery_days = ceil(19/21) = 1`; `review_days = 2` → `result_date = 2026-12-14 > 2026-12-13` → `fits_deadline = false`.

#### `EXT-07` · Completed A/B Test Analysis (`analyze_completed_test`)
- **Statement:** When a visible `ab_tests` record (`reported_on <= as_of`) relates to the case deliveries (or `analyze_completed_test` is active), emit an `"analyzed"` object in `comparisons_json` with `comparison_id`, `arms`, `varied`, `held_fixed`, and `finding` reporting spend/counts, primary and secondary values for each arm, secondary pass/fail, and whether the creative element is truly isolated (`varied` has 1 element vs. confounded multi-element changes).
- **Tables Read:** `ab_tests`, `delivery_report`, `outcome_reports`, `secondary_reports`.
- **Confidence:** `proven by samples`
- **Example Case:** `case_32` (`ab-test_32`): oolong (`18` pickups at `$2`, `2%` cancel) beat matcha (`12` at `$3`, `3%` cancel), **but** `varied` lists `["flavor", "composition"]` (1 cup vs 2 cups) so credit applies to the still as tested, not cup count alone.

#### `EXT-08` · Peer Benchmark Comparability (`peer_benchmark_requested`)
- **Statement:** When the question asks to compare or borrow from a peer ad (`ads.ad_source == 'peer'`, linked via a peer scope with `case_id IS NULL` in `case_scopes`), verify comparability across **goal/event**, **audience/market**, **measurement_definition** (e.g., 48-hour window vs. full campaign rule), and **review window (`window_days`)**.
  - Never use peer performance numbers to fund or rank client ads.
  - Only treat peer performance as a numerical benchmark when all four match; otherwise cite the creative idea qualitatively (`creative_recommendations_json`) and explain the non-comparability in `rationale`.
- **Tables Read:** `ads` (`ad_source`, `brand`, `ad_copy`, `media_path`), `case_scopes` (`case_id IS NULL`), `outcome_reports.measurement_definition`, `secondary_reports.window_days`.
- **Confidence:** `stated in the question text` (and `problem_statement.md`).
- **Example Case:** `case_72` (`delivery_1984`, `ad_91` Meesho, `scope_1096` with `case_id = NULL`): check `measurement_definition` before treating Meesho's rate as a benchmark for Flipkart, while borrowing its creative angle if relevant.

#### `EXT-09` · Question-Stated Exclusions & Reopen / Top-Up Advice (`question_exclusions`, `reopen_or_top_up_requested`)
- **Statement:**
  - `question_exclusions`: Exclude any scope, region, or ad explicitly declared closed/unavailable in `question` (`PREC-01`).
  - `reopen_or_top_up_requested`: When budget remains unallocated because a passing scope/ad hit its cap (`scope_remaining == 0` or `ad_limit == 0`), identify the best-ranked passing route to reopen/top up and cite its historical primary & secondary metrics in `rationale`.
- **Tables Read:** `marketing_requests.question`, `case_scopes`, `ad_limits`.
- **Confidence:** `proven by samples` (`case_04` closure, `case_31` expansion, `case_35` reopen).
- **Example Case:** `case_04`: `"Boston is closed for this buy"` (matches `scope_103.max_spend_usd = 0.0`); `case_35`: West Midlands route stopped taking appointments → recommend reopening the cheaper passing route to absorb unused budget.

#### `EXT-10` · Language Alignment Check (`language_check_requested`)
- **Statement:** Check **both** the ad creative language (`ads.ad_copy`, `ads.cta`) and the target audience language setting:
  1. Read audience language from `case_scopes.language` (if non-null) **AND** check `case_scopes.audience` for explicit language preferences (e.g., `"Preferred language: Marathi"`). If `case_scopes.language` is `NULL`, rely on `case_scopes.audience` or country/region context and explicitly note the missing field.
  2. Detect ad copy language using deterministic script/lexicon checks first (e.g., Devanagari/Telugu/accented Spanish) and **use an LLM classification fallback for short or ambiguous copy**.
  3. Flag any language mismatch between copy and audience setting, and ensure proposed A/B tests isolate language vs. visual/offer changes.
- **Tables Read:** `case_scopes` (`language`, `audience`, `region`), `ads` (`ad_copy`, `cta`).
- **Confidence:** `inferred` (aligned with `problem_statement.md` and `case_388`, `case_638`, `case_642` inspections).
- **Example Case:** `case_642`: `scope_1462` has `language = 'es-US'` and `audience = '... Preferred language: Spanish'`; `ad_191` copy is Spanish (`"Prueba el proceso..."`) while `ad_107` is English (`"Try the Payment Link..."`).

#### `EXT-11` · Video Timestamp & Segment Engagement (`video_timestamp_requested`)
- **Statement:** When evaluating a video creative or opening-shot test, join `video_segment_metrics` (`reported_on <= as_of`) to `delivery_report` (`delivery_id`), convert `segment_start_ms` / `segment_end_ms` to `MM:SS–MM:SS` (using tenths `MM:SS.s` when milliseconds are not whole seconds, e.g., `7800 ms` → `00:07.8`; `3000–4000 ms` → `00:03–00:04`), compute segment engagement (`cta_clicks / playbacks_at_start`, or per 100 starts), and cite `video-segment_XX` in `creative_recommendations_json` and `evidence_refs_json`. Use qualifying outcomes (not segment clicks) to decide funding.
- **Tables Read:** `video_segment_metrics` (`segment_report_id`, `delivery_id`, `segment_start_ms`, `segment_end_ms`, `playbacks_at_start`, `playbacks_at_end`, `cta_clicks`, `reported_on`), `ads.media_path`.
- **Confidence:** `proven by samples`
- **Example Case:** `case_01` (`delivery_03`): `video-segment_02` (`3000–4000 ms` → `00:03–00:04`) had `36` CTA clicks from `690` playbacks → recommend testing as opener. `case_34`: `video-segment_473` (`00:04–00:07.8`) had `29 / 549 = 5.28` per 100 starts vs `0.71` in opening.

#### `EXT-12` · Source Attribution & Measurement Caveats (`source_attribution`, `measurement_caveat_present`)
- **Statement:**
  - `source_attribution`: Match the question-cited count across **all** `case_scopes` for `case_id` (`eligible == 1` and `eligible == 0`) via `delivery_report` and `outcome_reports` (`reported_on <= as_of`) to identify the exact `delivery_id` and `scope_id`, explaining why surface labels (e.g., city name alone) or funnel events cannot be booked.
  - `measurement_caveat_present`: Explicitly contrast `stage == 'funnel'` counts (or non-qualifying `measurement_definition` exports such as 14-day rolling dashboards or 48h peer rules) against the qualifying `stage == 'outcome'` counts used for funding.
- **Tables Read:** `case_scopes`, `delivery_report`, `outcome_reports` (`event`, `stage`, `count`, `measurement_definition`).
- **Confidence:** `proven by samples`
- **Example Case:** `case_02`: Chicago's `30` kit requests came from `delivery_20` in ineligible `scope_35` (`eligible = 0`), not eligible Chicago `scope_40` (`ad_04`, `19` requests). `case_46`: `delivery_1963` in ineligible `scope_1081` only reports `outbound_click` (`1415`, `funnel`), not qualifying cross-posts.

#### `EXT-13` · New Creative Brief Generation (`new_creative_brief_requested`)
- **Statement:** When requested to propose a brand-new creative concept (no base variant modified), emit an object in `creative_recommendations_json` with `ad_variant_id: null`, specifying the `element`, scene/visual, copy/headline, and CTA in `proposed_change`, grounded in `ads`, `media/`, and `evidence_refs_json`.
- **Tables Read:** `ads`, `media/*`, `outcome_reports`, `secondary_reports`.
- **Confidence:** `stated in the question text` (and `output_json.md`).
- **Example Case:** `case_275` asks for a brief for one new still-image ad for Renault in Greater London, specifying what a small-fleet owner should see and read, informed by Renault's ads and peer Ford Pro UK's creative.

#### `EXT-14` · Question-Provided Audit Counts & Worst/Best-Case Uncertainty Bounds (`forecast_with_uncertainty`)
- **Statement:** When the question supplies resolved vs. unresolved cohort counts (e.g., `98` adjudicated with $k$ misroutes out of `100` fixed cohort, `2` unresolved) and requires worst-case compliance under `L%`:
  - Compute **best-case rate** = $\text{round}(k / D \times 100,\ 2)$ (assuming 0 unresolved failures).
  - Compute **worst-case rate** = $\text{round}((k + U) / D \times 100,\ 2)$ where $U$ is the unresolved count.
  - Fund the variant **only if worst-case rate satisfies `secondary_operator` `L%`** (`<= L` or `>= L`); otherwise mark as failing / ineligible today and report both bounds plus additional tolerable failures in `rationale`.
  - Include explicit uncertainty/forecast fields in `decision_metrics_json` / `comparisons_json` only when the case requires reporting them, and always summarize both bounds in `rationale`.
- **Tables Read:** `marketing_requests.question`, `secondary_reports` (`numerator`, `denominator`), `marketing_requests.secondary_limit_pct`.
- **Confidence:** `stated in the question text`
- **Example Case:** `case_642` (`L = 2%`, `D = 100`, `98` adjudicated with `0` misroutes, `2` unresolved; DB `secondary-report_2494` has `numerator = NULL`): best-case = `0.0%`, worst-case = `(0 + 2)/100 = 2.0% <= 2%` → passes; tolerates `2` additional misroutes (`2` total). `case_643` (`1` misroute in `98`): best-case = `1.0%`, worst-case = `(1 + 2)/100 = 3.0% > 2%` → fails today.

---

## Deterministic Execution Checklist (Step-by-Step for Any Case)

1. **Load Request & Cutoff (`VIS-01`, `PREC-01`):** Read the row from `marketing_requests.csv` (or sample CSV); extract `case_id`, `campaign_id`, `as_of`, `decision_deadline`, `budget_usd`, `objective`, `success_event`, `outcome_value_usd`, `incentive_cost_usd`, and `secondary_*`. Read `campaign_briefs/*.md` only for context.
2. **Extract & Cross-Check Case Switches:** Run the dual extractor (regex baseline + LLM) per `code/case_switches.md` to obtain active conditional switches (`block_mode`, `question_exclusions`, `shared_ad_group_cap`, `test_deadline`, etc.).
3. **Filter Visible Records (`VIS-02`..`VIS-05`):** Query SQLite tables applying all `<= as_of` visibility gates, selecting latest report versions (`(reported_on DESC, report_id DESC)`) and latest active `ad_limits` (`effective_on <= as_of AND reported_on <= as_of`, ordered by `(effective_on DESC, reported_on DESC, limit_id DESC)`).
4. **Classify Scopes & Check Pooling (`ELIG-01`, `ELIG-02`, `POOL-01`):** Separate eligible client scopes, closed client scopes, and peer scopes (`case_id IS NULL`). Pool multi-delivery `(scope_id, ad_id)` pairs only if `POOL-01` permits.
5. **Compute Metrics, Statuses, & Conditional Gates (`MET-01`..`MET-04`, `ELIG-08`..`ELIG-11`, `EXT-14`):** Calculate `primary` and all `secondary` values, statuses, and `meets_limit`, applying any stricter question constraints (`PREC-01`) and creative/language checks (`EXT-10`, `ELIG-11`).
6. **Check Abstention (`ABST-01`):** If a source/cross-check disagreement flips which placement wins, abstain (`allocations_json = []`); otherwise apply the database + stricter reading and note any discrepancy.
7. **Allocate Budget (`ALLOC-01`..`ALLOC-08`):** Use `ALLOC-07` / `ALLOC-08` if block/bundle mode is active; otherwise rank passing candidates per dollar (`ALLOC-02`), break ties (`ALLOC-03`), fill greedily (`ALLOC-04`), and compute `unallocated_budget_usd` (`ALLOC-05`).
8. **Compute Requested Extras & Assemble Output (`EXT-01`..`EXT-14`, `OUT-01`..`OUT-03`):** Compute tolerance, counterfactuals, test cost/deadline fit, peer/language/video checks, creative recommendations, comparisons, evidence refs, and `rationale`, rounding floats to 2 decimals.
