# ADR 0016: CNBV backfill contract

- Status: Accepted
- Date: 2026-12-26

## Context

The roadmap loads history month by month after the first slice: a 13-month pilot, then 2025–2026,
then 2024, 2023, and 2022. A long load can stop halfway, and one bad month must not block the rest.
The CNBV historical file already contains every month, so a backfill is one download and many small
writes. This ADR fixes how the load is divided, resumed, and quarantined. ADR 0011 still governs
parsing, and ADR 0012 still governs meaning, revisions, and review.

## Decision

### One window, one run per month

`mbm backfill --from YYYY-MM --to YYYY-MM` observes and parses the CNBV package once. A window run
stores the files and catalogs the release. Every month then has its own ingestion run, and its facts,
decisions, and final status commit in one transaction.

The completed run of a month is its checkpoint. It commits together with the facts, so no other table
keeps progress. The run parameters keep the month, the number of source rows, and the
SHA-256 of those rows.

### Resume

`--resume`, the default, skips a month only when a completed run exists with the same source file,
source definition, parser, identity definitions, and row hash. Anything else is processed again.
A month whose latest run failed is never skipped. `--no-resume` processes every month. Both are safe: an
equal value never creates a second fact. Use `--no-resume` after a new concept version or a change in the parser of `ingest-cnbv-slice`, because a
checkpoint does not cover them.

A month run that follows a failed run of the same month points to it as its restart. A process that is
killed cannot close its run, which stays `running` without a restart link. Its facts are safe.

### Quarantine

A month is complete when every target bank and concept has a value under both `saldo` codes. A month
with an absent or blank value creates no fact. Its run fails, and a `BLOCKER` issue lists what is
missing. The gap stays explicit; no value is estimated or carried forward. A month that fails for its
own data is quarantined in the same way, and the load continues. The same gap in the same file keeps one open
issue, however many times it is loaded.

An error that is not about one month stops the load: the database, changed definitions, a newer
source snapshot, or an unknown concept, scope, or label. Committed months stay. A repeated source row
or a missing catalog entry stops the window before any month, because it puts the whole file in
doubt. A window that ends after the source does is an operator error and loads nothing.

### Acceptance

Each month is a slice under ADR 0012, so the policy `cnbv_slice_clean_root` version `1` applies with
that month as its newest target month. Its new facts are accepted only if the source already holds a
later month. Revised values stay pending for a person.

### Quality report

A window may be extended only when `mbm backfill-report` says so. The report reads and never writes.
A month is ready when all of these hold:

- a completed run exists, and neither the latest run of the month nor the latest load that covered it
  failed;
- every bank, concept, and `saldo` has a current fact, and every one is publishable;
- the amounts rebuilt from the stored facts are the ones that the run read;
- no `BLOCKER` or `REVIEW` issue of the month's runs or facts is open.

Each run records one hash of the exact text and one of the amounts. If CNBV prints the same amounts in
another way, the facts do not change and the month stays ready with the note `text_differs`. The note
`unfinished_run` marks a run that started and never ended, for example after a killed process.

A revision that a person rejects keeps its month blocked with `pending_review`, although the earlier value
is still publishable: the source and the monitor disagree, and that must stay visible.

Ask for the report over the whole loaded window. If a load stops in the middle, the failed month blocks,
but the months after it still show their earlier state.

Two warnings only inform: a balance that moves 25% or more in one month, and a January net income that is
not smaller than the one of December. The 25% is a reading aid, not a methodology.

### Production load

The manual workflow `Load CNBV history` runs on `main` only. It publishes the reviewed definitions,
loads one window, and stops if the report is not ready. Only then does it calculate and publish metrics.
It refuses the newest month of the source (`--closed-months-only`), because those facts would wait for a
person one by one, even after a later month arrives. Publishing always covers every stored month, not only the window.

### Limits

The first allowed month is January 2022. A stored fact is not a comparable one: canonical mappings
start on the first reviewed day in `config/mappings.yml`, and earlier facts produce no metric.

## Invariants

- One month commits completely or not at all.
- A resumed load ends with the same facts as an uninterrupted one.
- A month without complete data has no facts from that run and a visible reason.

## Consequences

Each load leaves one run per processed month in the audit history. A new source file makes every
month eligible again, which costs a comparison but adds only the values that changed.

A `BLOCKER` issue from a quarantined month stays open until a person resolves it, even after a later
run completes the month.

## Amendment — 2026-12-26: every bank

The window covers every bank with figures in the CNBV series since January 2022: 56 banks and the system
total. Until now it covered four banks.

- **Reporting dates.** Eight banks start or stop reporting inside the window. Their registration in
  `config/institutions.yml` has the first month and, if it applies, the last month with source figures. The
  reader repeats those dates and a test keeps both equal. Outside its dates a bank is not expected. Inside
  them, an absent bank or value still quarantines the month.
- **Reviewed gap.** CNBV prints net income, but no loans (total or by stage) or deposits row, for Citi México
  (`040124`) from January to July 2022. Those values are not expected and nothing replaces them. The metrics that need them
  have no value and record `missing_input`. A blank value still blocks the month.
- **Labels.** The catalog label is checked for the banks with rows in the month.
- **Unknown banks.** A bank code with values but without a definition does not stop the load. The month keeps
  the code in its run, and the output and the quality report show it, until a reviewed definition adds it.
- **A bank that stops reporting later.** The first month without it is quarantined until a person reviews
  the reason and adds its last month to the reader only. A published registration cannot be closed, so its
  metrics keep recording `missing_input`.
- **Loading over existing months.** New banks change the rows of every month, so a run over loaded months
  adds the missing values and keeps the stored ones. Load the whole window in one run: the metrics expect every
  registered bank in every stored month, and a partial load records thousands of `missing_input` warnings that
  close only when the other months arrive.

The code identifies the bank, not its name: `040138` was ABC Capital and is now Ualá. A registration date is
the start of evidence, not a licensing date (ADR 0012).

## Rejected alternatives

- A checkpoint table: it repeats what the run history already says.
- One transaction for the whole window: one bad month would discard all of them.
- Storing the available banks of an incomplete month: the gap would be easy to miss.
- Taking any absent bank as closed: a truncated file would look like a complete month.
