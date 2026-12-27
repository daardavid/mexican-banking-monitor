# Saver alert backtest

`mbm backtest-saver-alerts` runs the pure saver alert engine over CSV exports of the
public tables. It does not use the network, does not write to a database, and does not
send notifications or store alerts.

```powershell
mbm backtest-saver-alerts `
  --indicators indicators.csv `
  --metrics metrics.csv `
  [--public-dates config/came_public_dates.csv] `
  --output out
```

The command writes `alerts.csv` and `report.md` in Spanish. The inputs have the public
table columns: `official_indicators_v1` for `indicators.csv` and
`regulatory_bank_metrics_v1` for `metrics.csv`. The rules are in
`config/saver_alerts.yml`; all of them are `draft`, and the engine refuses draft rules
unless `backtest` mode is used. Thresholds are candidates that a person must approve
(ADR 0025). The same file lists `excluded_subject_codes` (currently
`banca_multiple_total`), validated aggregate subjects that are removed before every rule
and monthly digest and counted as `excluded_subject_code` in the report.

## Rules

All rules run through one evaluator in `(known_on, period_end)` order, where
`known_on` is `public_on` or, without it, `period_end`. Each rule has one code path for
both data-month and public-date modes.

- `nicap_category_drop`: a SOFIPO category gets worse (higher) than its last month with
  a valid category. Categories are 1 to 4. Category `0` appears in the source data with
  `requirement=0`; the reader only keeps it as text, so the engine excludes it with the
  counted reason `category_0_undefined`. Rows whose status is only a reader problem
  (`status_reason = nicap_row_check_failed` or `verification_status = not_verified`)
  are ignored as neither the current nor the previous category and counted once as
  `reader_problem_status`.
- `icap_below_minimum`: a bank's ICAP crosses from at or above the general reference
  `minimum_percent` (10.5%) to below it. Exactly 10.5% does not warn, crossing below
  warns once, and a bank already below does not repeat. The warning explains the ICAP
  and says it fell below the general reference of 10.5%, and that larger banks are
  asked for more. Claude chose this level because 7 of the 8 crossings below 12%
  reversed within 3 months in the backtest; the owner can change it.
- `unusual_delinquency_rise`: a monthly IMOR rise is strictly larger than every monthly
  change in the trailing 36 months (the 36 earlier changes ending in months T-36 to
  T-1), has at least 12 earlier month-to-month changes, and is at least 0.50
  percentage points. Values hidden by `minimum_amounts` in `config/analytics.yml` are
  neither alerted nor compared.
- `sofipo_missing_data`: a SOFIPO that had a valid NICAP category stops having one in
  the next published data month while at least half of the SOFIPOs observed that month
  still have a category. It alerts once per gap and repeats only after a category
  returns and is lost again. Rows with `status_reason = nicap_row_check_failed` or
  `verification_status = not_verified` are counted as `reader_problem_status` and never
  alert, because that is our reader's problem, not missing CNBV data. For CAME it
  would have alerted in January 2025, but that depends on what CNBV showed then, which
  is not proven.
- `monthly_summary`: digest of available values with the previous value and month of
  each. It is not a warning. NICAP values above 1,000% show as “más de 1,000%”. Its
  `icap_note_below_percent` (12.00%) adds “Está por debajo de 12%, cerca de la
  referencia general de 10.5%.” to a bank row below 12%, or “Está por debajo de la
  referencia general de 10.5%.” below 10.5%; the reference comes from the ICAP rule's
  `minimum_percent` in configuration. Exactly 12.00 gets no note and exactly 10.5 gets
  the first note. The note is not a warning and is not counted as one.

Our own CAME label is “Consejo de Asistencia al Microemprendedor (CAME)”; labels that
come from CNBV are not altered.

Warning texts start with the institution name, use plain Spanish with “tú”, and end
with “Es un dato para revisar: por sí solo no dice qué va a pasar.” and the source. Trailing
PDF footnote marks in labels (`CAME 3/`, `Auxi 5/`, `⁴/`, `/10`) are removed by the
tested `clean_subject_label` function; names with real internal digits are untouched.

Gaps: the category and ICAP rules compare with the last known earlier month and name
its month in the text. The delinquency rule requires consecutive calendar months.

## Point in time and known closures

The public tables do not say when each value became public and show today's version.
The report says so at the top and uses the data month for the main backtest. Only the
CAME section uses public dates from `config/came_public_dates.csv` (taken from
`docs/qa/came-before-closure.md`): all have a printed date or, in two cases, an inferred
date (January and December 2024). For those two the earlier inferred date is used
because the notice was replaced later only for another company, and the printed notice
does not prove the earlier date; the note says the value may have been public earlier.
Values without a public date are not used there. The replay processes values by public
date: an older month that becomes public after a newer month is ignored and counted
(`out_of_order_ignored`).

`config/known_closures.csv` lists only the closures documented in
`docs/qa/came-before-closure.md`: CAME, Financiera Auxi, and Acción y Evolución, with
subject code, name, event, date, and source URL. A closure counts as later only when its
date is after the alert's data month. Other closures are not listed in the repository,
so the possible-noise count can still overstate noise. Under the closures, the report
shows once that CNBV modified its tables of December 2023 to April 2025 on 6 November
2025, so what a saver could see then is not proven, and counts how many missing-data
alerts fall in that data-month range.

## Report

The report opens with a 10-line plain Spanish summary for a non-technical owner:
alerts per month, expected alerts for a person with 3 institutions per year, possible
noise, CAME, and what must be decided. The expected rate uses institution-months
actually observed (a subject and month with at least one observation of an indicator
used by a warning rule, including SOFIPO rows without a value): warnings /
institution-months × 12 × 3, shown separately for SOFIPOs, banks, and overall, with an
explanation in plain words, instead of dividing by all subject codes over the full
period. The report includes alerts per kind and data month (median, maximum, months
with none), reversed warnings split into “institución que después cerró” and “sin
cierre documentado (posible ruido)”, the alerts before each documented closure by data
month, the December 2023 to April 2025 modification caveat once under the closures with
its affected alert count, how many digest rows and banks carry each ICAP digest note,
three-month reversal status (`se revirtió en 3 meses` — a return in month 3 counts and
in month 4 does not — and `sin tiempo para saber` in the last three months), sensitivity
tables for ICAP levels 10.5, 11, 12, 13 and IMOR minimum rises 0.25, 0.5, 1.0, exclusion
counts, and the CAME public-date section with the note that the missing-data alert
depends on what CNBV showed then, which is not proven.
