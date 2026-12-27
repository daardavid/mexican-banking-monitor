# ADR 0024: Official indicators

- Status: Accepted
- Date: 2026-12-26

## Context

Several readers already verify numbers that an official source calculated: bank CCF, CCB, and ICAP
from CNBV capital files; SOFIPO NICAP and capital balances from CNBV files; and CETES 28 days,
UDI, and INPC from Banxico. These numbers are ratios and series that the source publishes. Annual
inflation is the exception: MONITOR calculates it from two INPC values and marks it `calculated`.
None of them are raw line items of a bank.

The dashboard needs these values, but putting them in `reported.reported_facts` would mix them
with bank line items and would require registry concepts, mappings, and review decisions for each
series. Calculating them as metrics would also be wrong because the source already calculated them.

## Decision

- Store them in `reported.official_indicator_values`, a private append-only table. Each row keeps
  the indicator code, subject, period, source provenance, verification status, unit, value, and
  the Git commit of the loader. A row with no value must say `not_available` or `not_verified`.
- The latest revision of each indicator is copied to `public.official_indicators_v1` by
  `mbm publish-official-indicators`. This public table is read-only for anonymous clients and is
  rebuilt from the private table, not edited by hand.
- `mbm load-official-indicators` reads one source at a time and writes one transaction. It uses
  exact `Decimal` values and never uses floating point arithmetic.

## Revisions

- The key is `(indicator_code, subject_code, period_end)`. A changed value, unit, status,
  category, or status reason adds `revision + 1`. An equal reload is unchanged.
- A `single_file` bank capital value never replaces a stored `verified_two_files` value. If the
  values differ by at most 0.005 it is unchanged; a larger difference fails and asks for both
  files.
- A record without a value does not replace a stored value by itself. The whole load stops and names
  the keys. After a person reviews them, `--accept-missing` records the withdrawal as a new revision
  without a value, and the public table then shows that the value is not available.
- A stored key that the source no longer lists stays as it is. The load reports how many there are
  between the first and last period of each indicator in its files. A value that Banxico withdraws is
  one of these, because its reader skips dates without a value.
- A change of only the label or the source file adds no revision: the first provenance stays.
- `period_end` is the last day of the month for monthly indicators. CETES and UDI keep their own date.
  Banxico dates the INPC by the first day of the month; that date stays in the locator.
- Rows are never deleted from the private table. Duplicate keys in one load are an error, and a
  failed load writes nothing.

## Why not the metric engine

Official indicators are already calculated by CNBV or Banxico, except annual inflation. The metric engine calculates
MONITOR values from publishable facts under versioned definitions, review decisions, comparability
rules, and derived lineage. These indicators do not have two reported fact inputs to calculate from
and are not judgments by MONITOR. Keeping them separate preserves the meaning of reported facts
and metric observations.

## Why ADR 0022 does not change

ADR 0022 says the database core can accept a second regulator without a migration, while
configuration, ingestion, and metric subjects stay tied to CNBV. Official indicators are a
different serving path: they use their own private table and public table and never enter the
definitions, reported facts, canonical views, or metric engine. The multi-regulator boundary and
its subject perimeter for CNBV metrics remain exactly as ADR 0022 describes.

## Consequences

- The private table is append-only with `service_role` SELECT and INSERT only. No anonymous or
  authenticated role can read it.
- The public table has row-level security and read-only grants for `anon` and `authenticated`,
  matching `public.regulatory_bank_metrics_v1`.
- The CLI rejects a source with a fatal file error or a capital month in conflict and writes
  nothing. It never prints secrets.
- Nothing is loaded in production by this change. Run the loader and publisher explicitly when
  the owner approves a load.
