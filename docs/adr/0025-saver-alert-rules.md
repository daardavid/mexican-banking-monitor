# ADR 0025: Saver alert rules and public-date CAME review

- Status: Proposed
- Date: 2026-12-27

## Context

Savers need plain, auditable warnings from the official NICAP/ICAP indicators and the
bank IMOR metric. The thresholds are proposals, the public tables do not record when a
value became public, and the CAME case showed that a value can become public after a
newer month. Nothing here should send email, store alerts, create accounts, or change
the database.

## Decision

- Implement five pure rules in `src/mx_bank_monitor/domain/saver_alerts.py`:
  `nicap_category_drop`, `icap_below_minimum`, `unusual_delinquency_rise`,
  `sofipo_missing_data`, and the digest `monthly_summary`. All outputs carry
  previous/new value and month, source, rule code and version, and plain Spanish text
  using “tú”, without recommendations or claims that an institution is safe or will
  fail. Warnings start with the institution name and end with
  “Es un dato para revisar: por sí solo no dice qué va a pasar.” and the source.
- Evaluate every rule with one evaluator in `(known_on, period_end)` order, where
  `known_on` is `public_on` when present and otherwise `period_end`. The data-month and
  public-date modes share one code path per rule. In public-date mode observations
  without `public_on` are excluded as `missing_public_date`; an older month arriving
  after a newer accepted month is ignored as `out_of_order_ignored`.
- Keep the rules and thresholds in `config/saver_alerts.yml` with lifecycle `draft`.
  The engine refuses draft rules outside backtest mode. The ICAP rule
  `icap_below_minimum` has one level field, `minimum_percent: "10.5"` (the general
  reference). It warns only when a bank's ICAP crosses from at or above 10.5% to below
  10.5%. Its text explains that ICAP is the bank's capital against the risk of what it
  lends and invests and that it fell below the general reference of 10.5%, and that
  larger banks are asked for more. Claude chose this level because 7 of the 8 crossings
  below 12% reversed within 3 months in the backtest; the owner can change it.
  The digest `monthly_summary` has `icap_note_below_percent: "12.00"` and takes the
  general reference from the ICAP rule's `minimum_percent` in configuration. For a bank
  with ICAP below 12% the digest row adds “Está por debajo de 12%, cerca de la
  referencia general de 10.5%.”; when it is below 10.5% it instead adds “Está por debajo
  de la referencia general de 10.5%.”. Exactly 12.00 gets no note and exactly 10.5 gets
  the first note. The note is not a warning and is not counted as one. The report states
  how many digest rows and banks carry each note.
  `config/analytics.yml` `minimum_amounts` continues to hide low-base IMOR values from
  alerts and comparisons.
- `unusual_delinquency_rise` compares the current rise with the 36 earlier monthly
  changes ending in months T-36 to T-1, inclusive; a bigger rise ending at T-36 blocks
  the alert and one ending at T-37 does not enter the window. `nicap_category_drop`
  ignores rows whose status is only a reader problem (`status_reason =
  nicap_row_check_failed` or `verification_status = not_verified`), neither as the
  current nor as the previous category; those rows are counted once as
  `reader_problem_status` and never alert.
- `sofipo_missing_data` marks the first data month when a SOFIPO that had a valid NICAP
  category (1 to 4) has none, while at least half of the SOFIPOs observed that month
  still have a category. It alerts once per gap, repeats only after a category returns
  and is lost again, and ignores rows whose status is only a reader problem. The rule
  uses data months; the report says that for missing-data alerts from December 2023 to
  April 2025, CNBV modified its tables on 6 November 2025, so what a saver could see
  then is not proven. The caveat appears once under the documented closures and counts
  how many alerts it affects.
- Subject codes listed in `excluded_subject_codes` in `config/saver_alerts.yml`
  (currently `banca_multiple_total`) are aggregates, not institutions. They are
  validated, removed before every rule and monthly digest, and counted in the report
  as `excluded_subject_code`.
- Strip trailing PDF footnote marks from labels (`3/`, `12/`, `⁴/`, `/10`) with one
  tested function `clean_subject_label`, without changing names that contain digits
  internally. NICAP summary values above 1,000% read “más de 1,000%”. Our own CAME
  label is “Consejo de Asistencia al Microemprendedor (CAME)”; CNBV source labels are
  not altered.
- Backtest from CSV exports with `mbm backtest-saver-alerts`; write `alerts.csv` and a
  Spanish `report.md`. The report opens with a 10-line plain Spanish summary covering
  alerts per month, the expected alerts for a person with 3 institutions per year,
  possible noise, CAME, and what the owner must decide. The 3-institution rate uses
  institution-months actually observed: a subject and month with at least one
  observation of an indicator used by a warning rule, including SOFIPO rows without a
  value; it is warnings / institution-months × 12 × 3, shown separately for SOFIPOs,
  banks, and overall, and never divides by codes over the full period. The report then
  includes per-kind/month counts, the three-month reversal split, sensitivity tables,
  exclusions, and the CAME public-date section.
- Use the CAME public dates from `config/came_public_dates.csv`, derived from
  `docs/qa/came-before-closure.md`, only for the CAME section: all have a printed date
  or, in two cases, an inferred date (January and December 2024). For those two the
  earlier inferred date is used because the notice was later replaced only for another
  company, and the printed notice does not prove the earlier date. Process by public
  date and ignore older months that arrive after a newer public month. Printed dates
  may have been public earlier.
- Add `config/known_closures.csv` with only the closures documented in
  `docs/qa/came-before-closure.md`: CAME, Financiera Auxi, and Acción y Evolución
  (subject code, name, event, date, source URL). In the report, split reversed warnings
  into “institución que después cerró” and “sin cierre documentado (posible ruido)”,
  list the warnings before each documented closure by data month, and state that other
  closures are not listed in the repository, so possible noise can still be overstated.
  A closure counts only when its date is later than the alert's data month.

## What a person must approve

- The ICAP warning level **10.5%** (the general reference) and the wording that the
  general reference is 10.5% and larger banks are asked for more. Claude chose this
  level because 7 of the 8 crossings below 12% reversed within 3 months in the
  backtest; the owner can change it. Also the digest note below **12.00%** (and its
  wording below 10.5%), which is not a warning, and that the report counts digest rows
  and banks carrying each note.
- The IMOR rise threshold **0.50 percentage points**, trailing window **36 months**, and
  minimum **12 earlier monthly changes**.
- The valid NICAP categories 1 to 4 and excluding category `0` as undefined.
- The new `sofipo_missing_data` rule: its half-of-SOFIPOs condition, once-per-gap alert,
  reader-status exclusions, and the CAME limitation.
- Changing any rule from `draft` to `active`, including the exact text and the decision
  to show the monthly summary as a digest.
- The known-closure list and the inferred CAME dates (January 2024 on 2024-04-11 and
  December 2024 on 2025-04-23), and the limitation that public tables do not provide
  publication dates.
- Whether “n.c.” and “n.a.” should count as missing like “n.d.”.
- That institutions which changed licence (Nu México became a bank in August 2026) or
  closed without being listed (the data of CIBanco ends in September 2025) appear as
  possible noise.

## Consequences

- No migration, artifact storage, email delivery, HTTP, or runtime scheduling is added.
- The backtest is deterministic and reproducible from Git plus the public CSV exports.
- The known-closure split is deliberately incomplete: only three documented closures
  are listed, so the possible-noise count can overstate noise.
- Until a person approves the thresholds and the new rule, they cannot run outside
  backtest mode.

## Rejected alternatives

- Treating category `0` as the best or worst category would invent a meaning the source
  reader does not document.
- Comparing by data month in the CAME section would let a late older notice create a
  false drop.
- Treating every reversed alert as noise would mislabel warnings for institutions that
  later closed.
- Treating a reader verification failure as missing CNBV data would alert on our own
  reader's problem.
- Sending or storing alerts before threshold approval adds delivery state and urgency
  without an approved rule.
