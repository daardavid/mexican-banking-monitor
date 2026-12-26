# ADR 0019: Yearly growth metrics and historical percentiles

- Status: Accepted
- Date: 2026-12-26

## Context

With historical CNBV data mapped back to January 2022 for loans and deposits and input addressing
established in [ADR 0018](0018-metric-input-addressing.md), the intelligence layer needs
year-over-year growth and historical context for each bank's monthly metric values.

Two constraints shape the design:

- Only four banks are currently covered. A cross-bank percentile over four observations has little
  meaning and would mislead readers.
- The first twelve months of a series (January to December 2022) have no prior-year base in the
  mapped history. Treating them as quality gaps would generate false warnings on every run.

## Decision

### Stored yearly growth metrics

Add two active metrics in `config/metrics.yml` backed by a new `growth` implementation in
`src/mx_bank_monitor/domain/metric_engine.py`:

- `loans_yoy_growth` (`gross_loans`, `individual_legal_entity`)
- `deposits_yoy_growth` (`traditional_deposits`, `individual_legal_entity`)

Both use roles `current` (offset `0`) and `base` (`period_offset_months: 12`), exact `Fraction`
arithmetic `current / base - 1` rounded once with `ROUND_HALF_EVEN` to 18 calculation places
(displayed as percent to 2 places), in nominal pesos without inflation adjustment.

- If `base <= 0`, the value is undefined with reason `base_not_positive`.
- If `current < 0`, the value is undefined with reason `current_negative`.
- A subject month whose offset input falls before the earliest available `period_end` in
  `semantic.canonical_observations_v2` for that concept, scope, and institution address of any
  subject bank is not a candidate month and opens no `missing_input` issue. A bank missing a base
  month inside the available history still opens the normal explicit gap, and any already stored
  observation or open warning keeps its month expected.

### Unstored historical percentiles

Define historical percentiles in a new version-controlled `config/analytics.yml` (starting with
`percentiles`, later extended with `rankings` and `alerts`) and compute them in a pure module
`src/mx_bank_monitor/domain/percentiles.py` directly over rows published in
`public.regulatory_bank_metrics_v1`.

- `historical_percentile` v1 places one bank and month within that same bank's own values for the
  same metric over a trailing 36-calendar-month window ending in the selected month (inclusive).
- Method: mid-rank `(count_below + count_equal / 2) / n * 100`, computed with exact `Fraction` and
  rounded once with `ROUND_HALF_EVEN` to 1 decimal place (`Decimal` from `0` to `100`).
- Eligibility: at least 13 comparable observations (`minimum_observations: 13`), comparability
  restricted to `[EXACT]` (`PROXY` always excluded), and matching `metric_definition_version`.
- Explicit coverage: the result exposes `window_start`, `window_end`, `observations_used`,
  `metric_observation_ids`, missing months inside the window (starting from the bank's first month
  with a value or `window_start`, whichever is later), months excluded for comparability, months
  excluded for another metric definition version, and the exact reason when unavailable
  (`missing_value`, `not_comparable`, or `not_enough_history`).

### What is stored and what is not

- **Stored in PostgreSQL (`metrics` and `public.regulatory_bank_metrics_v1`):** `loans_yoy_growth`
  and `deposits_yoy_growth`. They depend on private canonical observations and reported facts, so
  the metric engine persists their exact values and fact-level lineage in audited runs.
- **Not stored in PostgreSQL (`publish-definitions` ignores `config/analytics.yml`):**
  `historical_percentile` and future analytical views in `config/analytics.yml`. A historical
  percentile has no reported facts of its own; it is a deterministic pure function over the already
  published public contract, and every output displays its definition code, `definition_version`,
  and SHA-256 hash prefix, and the detail lists the `metric_observation_id` inputs used.

## Consequences

- No database migration and no new dependency are required.
- Yearly growth values carry full reported-fact lineage to both the current month and the month one
  year earlier (including leap-year Februaries), and inherit automatic withdrawal on revisions or
  revocations from ADR 0018.
- The first twelve months of mapped history produce no false `missing_input` warnings, while gaps
  inside the history remain explicit. The start of the history is the same for all banks, so a bank
  that joins later gets a warning for each month without a base. Loading its earlier months closes
  them.
- A month in which every bank lacks the current value is not a candidate (ADR 0018), so it opens no
  growth warning. The backfill quality report shows that month.
- With mid-rank, a record high is below 100 (98.6 with 36 months) and a record low is above 0.
- Percentiles are reproducible from `public.regulatory_bank_metrics_v1` plus Git without growing
  the database schema or duplicating public rows, and never compare one bank against three others.

## Rejected alternatives

- **Percentile among the four covered banks:** with four banks, ranks jump in coarse steps and
  depend entirely on which four banks happen to be curated, misleading readers into reading a peer
  position as a market-wide distribution.
- **Yearly growth of net income (`net_income_ytd`):** cumulative net income can be zero or negative
  (making percentage growth economically undefined or sign-inverted), and 2022 has no `EXACT` net
  income mapping because banks could use two interest recognition methods.
- **Filling missing months by interpolation:** inventing intermediate values hides regulatory gaps
  and breaks the invariant that every analytical output traces to observed, accepted facts.
