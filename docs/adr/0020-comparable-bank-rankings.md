# ADR 0020: Comparable bank rankings

- Status: Accepted
- Date: 2026-12-26

## Context

With five active monthly metrics published to `public.regulatory_bank_metrics_v1` and versioned
analytics configuration established in [ADR 0019](0019-growth-and-historical-percentiles.md),
readers need a strict monthly ordering of the banks covered by MONITOR BANCARIO for one indicator
and one month.

Rankings carry methodological risks if computed loosely: mixing reporting scopes or metric
definition versions, including `PROXY` observations, hiding missing banks, or implying that a
four-bank ordering represents the entire Mexican banking system or grades banks as good or bad.

## Decision

Define comparable monthly bank rankings in `config/analytics.yml` under `rankings` (not stored in
PostgreSQL; validated in the editorial bundle and hashed with the same canonical SHA-256 function
as percentiles) and compute them in a pure module `src/mx_bank_monitor/domain/rankings.py` over
rows from `public.regulatory_bank_metrics_v1`.

Add one active definition, `comparable_bank_ranking` v1, covering all five active metrics
(`loans_to_deposits`, `loans_market_share`, `deposits_market_share`, `loans_yoy_growth`,
`deposits_yoy_growth`).

## Method

- **Comparability:** `[EXACT]` by default. Configuration and domain guards reject `PROXY` and
  `NOT_COMPARABLE`. Banks with non-allowed comparability are excluded and listed explicitly.
- **Scope and version homogeneity:** all participating observations must share one
  `reporting_scope_code` and one `metric_definition_version`. Otherwise no ranking is produced and
  the result fails closed with `mixed_scope` or `mixed_definition_version` (no silent fallback).
- **Minimum coverage:** at least `minimum_banks: 2` participating banks; otherwise no ranking is
  produced and the reason is `not_enough_banks`.
- **Exact descending order and ties:** participating banks are ordered from highest to lowest
  exact `Decimal` value (never rounded values and never `float`). Equal exact values share a
  standard competition position and skip the next position (`1, 2, 2, 4`), ordered by
  `institution_code` inside a tie. Two different exact values that format identically after
  display rounding keep their distinct positions and are not called a tie.
- **Visible coverage and provenance:** every result reports ranked entries (`position`,
  `institution_code`, `metric_value`, `metric_observation_id`), excluded comparability banks,
  missing banks, participating count, and covered count. The dashboard displays coverage, excluded
  and missing banks with reasons, the definition code, version, and 12-character hash prefix, a
  neutral explanation that the ranking covers only monitored banks (not the whole system) and that
  a higher position means a higher value rather than a better bank, and no simple average of
  ratios or value-judgment colors or wording.

## Consequences

- No database migration and no new dependency are required.
- Every ranking is deterministic, independent of input order, and reproducible from
  `public.regulatory_bank_metrics_v1` plus Git.
- Missing banks, `PROXY` values, and mixed scopes or versions remain visible and never silently
  degrade a ranking.
- Adding a new metric or changing ranking rules requires an explicit versioned update to
  `config/analytics.yml`.

## Rejected alternatives

- **Ranking of the whole system with four banks:** claiming system-wide ranks from four curated
  banks misleads readers about market position. Rankings explicitly state they order only covered
  banks.
- **Composite score:** combining unrelated ratios into one weighted score introduces arbitrary
  weights and value judgments ("better" or "worse" bank) outside an auditable regulatory core.
- **Average of positions:** averaging ranks across metrics is a form of composite scoring that
  hides scale differences, loses exact lineage to one metric, and violates the no-simple-average
  discipline.
- **PROXY with a mark:** keeping `PROXY` observations inside a strict ranking with a footnote
  still distorts the positions of `EXACT` banks. `PROXY` is excluded and reported separately.
