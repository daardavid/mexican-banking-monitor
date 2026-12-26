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
`--no-resume` processes every month. Both are safe: an equal value never creates a second fact. Use
`--no-resume` after a new concept version or a change in the parser of `ingest-cnbv-slice`, because a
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

- a completed run exists, and the latest run did not fail;
- every bank, concept, and `saldo` has a current fact, and every one is publishable;
- the source rows rebuilt from the stored facts give the hash that the run recorded;
- no `BLOCKER` or `REVIEW` issue is open.

The hash covers the exact text. If CNBV prints the same amounts in another way, the facts do not change
and the report shows `hash_mismatch` until a person looks at it.

Two warnings only inform: a balance that moves 25% or more in one month, and a January net income that is
not smaller than the one of December. The 25% is a reading aid, not a methodology.

### Production load

The manual workflow `Load CNBV history` runs on `main` only. It publishes the reviewed definitions,
loads one window, and stops if the report is not ready. Only then does it calculate and publish metrics.
Publishing always covers every stored month, not only the window.

### Limits

The first allowed month is January 2022. A stored fact is not a comparable one: canonical mappings
are valid from `2026-01-01`, so earlier facts produce no metric until a mapping for their period is
reviewed.

## Invariants

- One month commits completely or not at all.
- A resumed load ends with the same facts as an uninterrupted one.
- A month without complete data has no facts from that run and a visible reason.

## Consequences

Each load leaves one run per processed month in the audit history. A new source file makes every
month eligible again, which costs a comparison but adds only the values that changed.

A `BLOCKER` issue from a quarantined month stays open until a person resolves it, even after a later
run completes the month.

## Rejected alternatives

- A checkpoint table: it repeats what the run history already says.
- One transaction for the whole window: one bad month would discard all of them.
- Storing the available banks of an incomplete month: the gap would be easy to miss.
