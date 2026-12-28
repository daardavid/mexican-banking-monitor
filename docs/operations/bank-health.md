# Public bank health data

`salud.json` is the public health file for Mexican banks and SOFIPOs. It is built
without production credentials or keys inside a throwaway local Supabase database.

## Commands

```text
mbm download-health-files --output DIR [--months 20]
mbm export-public-health --output FILE [--current FILE] [--force]
mbm check-public-data --kind salud --new FILE [--current FILE] [--accept-revisions]
```

`download-health-files` reads the official CNBV files with TLS verification, one
second between requests, magic-byte checks, and size limits. Missing files (HTTP
404) are recorded but not saved. CNBV has used two spellings (`BE_BM_202410.xlsx`, and
`BE BM 202411.xlsx` since November 2024), so both are tried. A month older than three months must have at least
one of `ICAP_BM_YYYYMM.pdf` or `BE_BM_YYYYMM.xlsx`.

`export-public-health` reads `public.regulatory_bank_metrics_v1` and
`public.official_indicators_v1` with `MBM_DATABASE_URL`, builds the site contract,
and optionally merges the current published file. The merge keeps unchanged
publication dates, carries still-listed institutions in `arrastradas`, holds a
large `single_file` bank ICAP jump with a line in `avisos`, and records corrected
published values for `cambios-salud.json`. Values are not blocked just for a small
number of corrections. If only `generado` differs, nothing is committed.

`check-public-data --kind salud` validates the strict contract, rejects symlinked or
oversized files, checks month progress, counts, required large banks, ICAP and IMOR
ranges, sudden nulls, too many revised values, and large median monthly changes.

`load-official-indicators --capital-files DIR --isolate-capital-conflicts` is used only here. When
the PDF and the bulletin of a month disagree about a bank (CNBV corrected Bankaool for January and
February 2025 in only one of them), that bank gets no value for that month and the others are
loaded. The published file then keeps the last published value and says so in `avisos`. The
program never chooses between the two files. Without the option, as in production, one conflict
stops the load.

A bank capital value that only one file shows, and that moves more than 5 points and more than 50%
from the last month confirmed by two files, is held in the same way until a second file shows it.

## What stops a publication

The last published file stays, and the failed run shows the reason, when: a source file is damaged
or of another month; a month or the generation date goes back; the two CNBV files disagree on more than 10 banks in
one of the two newest months; one of the eight big banks is missing or has no number;
more than 2 banks or 3 SOFIPOs are missing; more than 20% of the numbers shown would be lost;
more than 25% of the published values of one indicator are corrected; more than 3 bank capital
values jump at once; a value is out of range; or the typical bank moves more than 5 points of
capital or 3 of delinquency in one month. After a person checks a real mass correction, run the
workflow by hand with `accept_revisions`.

## Backward test

On 28 December 2026 the months October 2025 to October 2026 were published one after another from
the real files: 25 of 25 publications passed. Three real jumps (Intercam, Hey Banco, Openbank)
were held until the second file confirmed them, and two SOFIPOs that left the table were carried
for one month. The last file has the same 87 institutions and the same values as the site. CNBV
does not keep old copies of its history file, so real corrections between copies could not be
replayed; they were tested with made-up changes.

## Workflow

`Read bank health` runs on manual dispatch and is scheduled for Thursdays at 14:47
UTC. The schedule does nothing unless the repository variable `AUTO_HEALTH` is
exactly `on`; it stays off after merge. Manual runs publish only when the `publish`
input is checked. The build job uses a local Supabase database on `127.0.0.1:54322`
and only the automatic `github.token`; it never uses production secrets or the
`production` environment. It downloads the CNBV files, loads the last 25 closed
months, calculates and publishes metrics, loads and publishes official indicators,
exports and checks `salud.json`, and uploads only that file. The publish job commits
`salud.json` and `cambios-salud.json` (newest 500 records) together on the `datos`
branch without force.

Public URL: `https://raw.githubusercontent.com/daardavid/mexican-banking-monitor/datos/salud.json`.

## Turning the schedule on or off

Set repository variable `AUTO_HEALTH` to `on` to let scheduled runs build and
publish. Set it to anything else, or delete it, to skip every scheduled run. The
workflow still runs by manual dispatch from `main`.
