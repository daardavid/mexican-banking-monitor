# ADR 0021: Deterministic alerts and ratio input drivers

- Status: Accepted
- Date: 2026-12-26

## Context

With historical percentiles ([ADR 0019](0019-growth-and-historical-percentiles.md)) and comparable
bank rankings ([ADR 0020](0020-comparable-bank-rankings.md)) derived directly from
`public.regulatory_bank_metrics_v1`, readers need deterministic monthly alerts that highlight
unusual figures across all published indicators and explain a ratio change in terms of its
published numerator and denominator inputs.

Alerts must remain auditable and neutral: every alert needs a versioned definition and traceable
observation inputs, `PROXY` observations must be excluded, unevaluated checks must remain visible
so "no alert" never hides missing data or short history, and outputs must never issue risk labels
or recommendations.

## Decision

Extend `config/analytics.yml` with `drivers` and `alerts` sections (not stored in PostgreSQL;
validated in the editorial bundle and hashed with `analytics_definition_hash`) and implement two
pure modules with no Pydantic, database, or dashboard imports:

- `src/mx_bank_monitor/domain/drivers.py` for exact ratio input decomposition (`ratio_input_effects`
  v1);
- `src/mx_bank_monitor/domain/alerts.py` for monthly deterministic alert evaluation across all
  covered banks and metrics (`historical_extreme` v1, `largest_monthly_change` v1, and
  `missing_value` v1).

Thresholds, windows, minimums, and comparability rules are editorial parameters in
`config/analytics.yml`. Changing any parameter or methodology requires a new `definition_version`.

## Method

### Midpoint ratio driver (`ratio_input_effects` v1)

Every active metric is either a ratio $R = N / D$ or a yearly growth rate $R = N / D - 1$ (declared
explicitly with `constant_offset: -1`). Between two consecutive calendar months $(N_0, D_0)$ and
$(N_1, D_1)$ with positive denominators, the month-over-month change is $R_1 - R_0 = N_1 / D_1 -
N_0 / D_0$. Using exact `Fraction` arithmetic:

- **Numerator effect:** $(N_1 - N_0) \cdot (1 / D_0 + 1 / D_1) / 2$
- **Denominator effect:** $(N_0 + N_1) / 2 \cdot (1 / D_1 - 1 / D_0)$

Why midpoint:

- **Zero residual:** in exact `Fraction` arithmetic, the two effects always sum identically to
  $N_1 / D_1 - N_0 / D_0$ without an unexplained interaction term.
- **Symmetry and order independence:** unlike sequential substitution (changing numerator first vs.
  denominator first), the midpoint decomposition does not depend on an arbitrary ordering of the
  two inputs and reverses sign cleanly when the two months are swapped.
- **Published-lineage verification:** both months must be consecutive calendar months, share one
  `metric_definition_version`, have allowed comparability (`[EXACT]`), have non-missing unique
  roles and positive denominators, and agree with the published `metric_value` after rounding
  $N / D + \text{offset}$ with `ROUND_HALF_EVEN` to 18 decimal places. Otherwise no driver is
  produced and the exact reason is returned.

### Deterministic alert rules

All rules restrict comparability to `[EXACT]` (configuration and domain guards reject `PROXY` and
`NOT_COMPARABLE`) and return both triggered alerts and every unevaluated `(rule, metric, bank)`
check with its exact reason, ordered stably by `(alert_code, metric_code, institution_code)`:

- **`historical_extreme` v1 (`percentile_extreme`):** references `historical_percentile` v1 (which
  must exist and cover every metric of the alert) on `loans_to_deposits`, `loans_yoy_growth`, and
  `deposits_yoy_growth`, with `low: 5` and `high: 95`. Fires when the bank's monthly percentile is
  $\le 5$ or $\ge 95$.
- **`largest_monthly_change` v1 (`largest_change`):** covers `loans_to_deposits`,
  `loans_market_share`, and `deposits_market_share` with `window_months: 36` and
  `minimum_changes: 12`. A change exists only between two consecutive calendar months inside the
  36-month window, both with allowed comparability and matching `metric_definition_version`; a gap
  never becomes a multi-month change. Fires when the absolute change from the immediately previous
  month is strictly larger than every other consecutive change in the window (ties do not fire),
  requiring at least 12 earlier comparable changes.
- **`missing_value` v1 (`missing_value`):** covers all five active metrics. Fires when a bank has a
  comparable published value in the previous calendar month and none in the target month while at
  least one other covered bank has a comparable published value in the target month. When all banks
  lack a comparable value in the target month, no alert fires and checks are reported as
  `no_other_bank_with_value`.

### Dashboard presentation

The Spanish dashboard adds `"Alertas del mes"` for the chosen month across all published metrics
(not only the selected indicator). Each alert is stated as one factual sentence (using
`"puntos porcentuales"` for changes in percentage metrics), followed by one factual sentence with the
change of the month, whether each input rose or fell, and the separately rounded effect of each input
on the ratio, because a deposit increase lowers a ratio. If the change cannot be decomposed, the page
says why. Coverage (evaluated vs. unevaluated checks), unevaluated reasons,
definition codes/versions/12-character hash prefixes, and a neutrality notice stating that an alert
marks an unusual figure to review and is not an opinion about the bank are always shown.

## Consequences

- No database migration, no new dependency, and no outbound notification channel are required.
- Every alert and driver is deterministic, independent of input order, and reproducible from
  `public.regulatory_bank_metrics_v1` plus Git.
- With 36 months of history, thresholds 5 and 95 select the two highest and two lowest months of a bank,
  and series that trend reach them often: in the real 2022–2026 data about one of five checks fires.
  A stricter threshold is an editorial decision and needs a new `definition_version`.
- Unevaluated checks remain explicit alongside `"Sin alertas este mes"`, preventing silent blind
  spots.
- Adjusting alert thresholds or driver mappings requires a reviewed PR and a new
  `definition_version` in `config/analytics.yml`.

## Rejected alternatives

- **Fixed percentage-point thresholds:** a single arbitrary cutoff (such as 2 percentage points) has
  very different meaning across market share, loan-to-deposit ratios, and yearly growth, and across
  banks of different scales. Bank-own historical percentiles and trailing window comparisons scale
  naturally without hand-tuned per-bank magic numbers.
- **Machine learning:** statistical or black-box anomaly models depend on training data,
  randomness, or opaque parameters that break deterministic reproducibility and simple human
  auditability over a small four-bank, 36-month regulatory dataset.
- **Sending notifications:** pushing emails, chat messages, or webhooks adds external delivery
  state, secrets, retry infrastructure, and false urgency before an explicit product need exists.
- **Storing alerts:** alerts and drivers introduce no new reported facts; they are pure functions
  over the already published public contract. Storing them in PostgreSQL would duplicate serving
  state and require schema and lifecycle machinery for derived read views.
- **Attributing causes beyond the inputs:** guessing macro, management, or credit-quality stories
  from balance-sheet ratios invents unverified claims. Drivers explain only the exact mathematical
  contribution of the metric's two published inputs.
