# ADR 0018: Metric input addressing and system market share

- Status: Accepted
- Date: 2026-12-26

## Context

ADR 0013 required every input of a metric observation to belong to the observation's own institution
and month. That rule cannot express market share (which divides a bank's balance by the banking
system total) or year-over-year metrics (which compare the current month with an earlier month).

In the CNBV historical series (`sh_datos_40`), the institution catalog includes `entidad = "5"`
labeled `"Total Banca Múltiple"`. Verification against the real CNBV file confirmed that for all
three curated concepts (`40100185`, `40100085`, `40100013`), both reporting scopes (`saldo` `130`
and `133`), and every month since 2021, row `"5"` equals the exact sum of all banks in the sector.

## Decision

### Input addressing

`metrics.metric_definition_version_inputs` gains two columns:

- `institution_id uuid null references registry.institutions(institution_id)`: when set, the input
  comes from that fixed institution instead of the observation's subject bank; when `null`, it
  comes from the subject bank itself.
- `period_offset_months integer not null default 0 check (period_offset_months between 0 and 120)`:
  how many months before `observation.period_end` the input's `period_end` lies.

Default values (`institution_id = null`, `period_offset_months = 0`) are omitted from metric
definition snapshots so existing single-bank, same-month hashes (such as `loans_to_deposits` v1)
remain unchanged.

### Market share methodology

- **Formula**: `share = bank value / published system total` for the same canonical concept, same
  month, and same reporting scope (`individual_legal_entity`).
- **Metrics**: `loans_market_share` (`gross_loans`) and `deposits_market_share`
  (`traditional_deposits`), using `implementation_key: market_share`.
- **Undefined cases**: a non-positive denominator yields `denominator_not_positive`; a negative
  numerator yields `numerator_negative`.
- **System total identity**: registered as `banca_multiple_total` with `registration_type:
  cnbv_aggregate_code` and `registration_code: "5"`. Published aggregates are never subjects of
  bank metrics; only institutions with a `cnbv_institution_code` registration are calculated as
  metric subjects. The engine enforces this rule; the database does not check it.
- **Candidate months**: a month enters calculation only when at least one offset-0 input of a
  subject bank exists, or when an existing observation or open warning already expects it. A total
  fact alone or an offset fact alone creates no new gap issues.

### Database guarantees

- `metrics.enforce_metric_observation_input_insert()` requires every stored input fact to belong
  to `coalesce(declared.institution_id, observation.institution_id)` and to have
  `fact.period_end = ((observation.period_end + 1) - make_interval(months => declared.period_offset_months))::date - 1`,
  using the first day of the next month so month ends and leap-year Februaries stay exact.
- `serving.current_metric_observations_v2` and `serving.publishable_bank_metrics_v2` apply the same
  addressing rules and include each input fact's `institution_code` and `period_end` in the public
  lineage JSON. Legacy v1 views remain untouched for forward-only migration safety.
- `serving.withdraw_metrics_after_review_decision()` uses `current_metric_observations_v2` and
  matches affected published rows using both fixed/subject institution and forward month offset, so
  accepting a conflicting chain or revoking a system total fact immediately withdraws every
  affected bank's market share for that month without touching unrelated metrics.

## Consequences

- Every market share value carries full reported-fact lineage to both the bank row and the
  published CNBV system total row.
- Adding a fifth entity (`"5"`) increases the CNBV backfill window from 24 to 30 expected facts per
  month; a month missing the total is quarantined.
- Prior-period addressing (`period_offset_months`) is structurally enforced and ready for
  year-over-year growth metrics without another schema migration.

- Definitions must be published before the backfill runs. Otherwise the fifth entity is not
  registered, and every month is quarantined until someone resolves its issues.
- The public lineage has two new keys, and an older dashboard rejects unknown keys. Update the
  dashboard before `mbm publish-metrics` runs with this version.

## Rejected alternatives

- **Summing only the covered banks**: produces a share of the covered subset rather than the
  Mexican banking system, and changes whenever a bank is added to coverage.
- **Storing the system total as a constant or outside `reported.reported_facts`**: loses CNBV
  artifact provenance, review governance, and automatic withdrawal on revisions or revocations.
