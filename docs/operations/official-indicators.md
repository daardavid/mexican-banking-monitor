# Official indicators

Official indicators are values that CNBV or Banxico already calculated, plus annual inflation, which
MONITOR calculates from Banxico's INPC. They are stored in the
private append-only table `reported.official_indicator_values` and published read-only in
`public.official_indicators_v1`. They do not enter reported facts or the metric engine (ADR 0024).

## Commands

Load one source at a time:

```text
mbm load-official-indicators --capital-files DIR
mbm load-official-indicators --sofipo-files DIR
mbm load-official-indicators --banxico-response FILE.json
```

`--capital-files DIR` reads `ICAP_BM_*.pdf` and `BE_BM_*.xlsx` files. It stores `bank_ccf`,
`bank_ccb`, and `bank_icap` in percent.

`--sofipo-files DIR` reads `SH_Sofipos.xlsm` and `ICAP_SOFIPOS_*.pdf` files. It stores the history
as `sofipo_<concept>` in MXN and the capital rows as `sofipo_nicap` in percent,
`sofipo_net_capital` in MXN, and `sofipo_capital_requirement` in MXN.

`--banxico-response FILE.json` reads a saved Banxico SIE JSON response without a token. It stores
`cetes_28d` in percent, `udi` in MXN per UDI, `inpc` as an index, and `annual_inflation` in
percent. Get that file with `mbm read-banxico ... --save-response FILE.json`, which preserves the
exact bytes returned by the API. The loader itself does not call Banxico and does not accept a
token: only the reviewed three-series response with accepted titles is read. Values without a
number (`N/E`) are skipped. UDI dates come as published and may include days after today; the
dashboard shows the latest UDI that is today or earlier without deleting future rows.

Publish the latest revisions to the public table:

```text
mbm publish-official-indicators
```

## Behavior

- Use exactly one source option per load. The command needs `MBM_DATABASE_URL` and a clean reviewed
  checkout for the Git commit recorded on each row.
- If a file has a fatal error, or a bank capital month is in conflict, the command writes nothing
  and exits with code 1.
- A reload with equal values is unchanged. A changed value adds a new revision. A row without a
  number for a stored number stops the whole load (see below). A `single_file` value never replaces a
  `verified_two_files` value: if it differs by more than 0.005, load both files.
- Publishing is one transaction. A row whose content did not change keeps its `published_at`.
- Anonymous clients can read only `public.official_indicators_v1`; they cannot read the private
  table.

## When the source withdraws a value

The load stops, writes nothing, and names the keys. Open the official file and compare. If the source
really withdrew the value, repeat the load with `--accept-missing`: it adds a revision without a value,
and the old value stays in the private history. If the reader is wrong, fix the reader first.

A row that the source no longer lists, or a date that Banxico leaves without a value, is only counted
(`absent=N`), between the first and last period of the files. Its last value stays public.

## Checked with the real files

Local load of all the files from January 2022 to October 2026:

| Source | Rows | Reading | Storing and publishing |
| --- | --- | --- | --- |
| Bank capital (CCF, CCB, ICAP) | 9,021 | 74 s | 1 s |
| SOFIPOs (NICAP and history) | 19,912 | 28 s | 1 s |

- The 28,933 published values equal the CSV files of the readers. Loading twice adds nothing.
- 24 months of bank capital come from one single file and keep the status `single_file`.
- Both tables use 25 MB.
- **Banxico was checked locally with a real response of 27 December 2026, not loaded in
  production.** The reader and the official-indicator loader use the saved response; the saved
  response contains the three reviewed titles and the values listed in
  `docs/operations/banxico-reader.md`. On 2026-12-27 the response was loaded in a local database:
  2,633 rows, and a second load changed nothing. UDI 2026-12-27, CETES 2026-12-24, and annual
  inflation for November 2026 and January 2022 were compared and equal to Banxico's public web
  page; the 2022 values of UDI and CETES were not compared (see `docs/operations/banxico-reader.md`).
  CETES, inflation, and UDI are still not stored or published in production, and no live API call
  was made as part of this local check.

## Dashboard

The local Streamlit dashboard reads only `public.official_indicators_v1` for its three
official indicator views: bank capital (ICAP, CCB, and CCF), SOFIPOs (NICAP and history),
and Banxico (CETES 28 days, annual inflation, and UDI). It uses the publishable key only,
shows missing or unverified values without numbers, marks single-file bank capital months,
shows source files and locators, and treats a missing table (HTTP 404 with code `PGRST205`
on the first page) as an empty section. Nothing is published by the dashboard. Month tables
show the CNBV name of that month, with the current name in parentheses when it is a
different name; selectors keep the newest name and list earlier different names under the
selector. SOFIPO states explain the CNBV marker or verification result, and a footnote mark
adds a notice that the CNBV adds a note.


## Status

The migration is deployed. The bank capital and SOFIPO indicators were loaded and published once on 27 December 2026
(UTC): 9,021 and 19,912 rows. No Banxico indicator is loaded in production; a real response was
checked locally only. Load and publish again only when the owner approves it.
