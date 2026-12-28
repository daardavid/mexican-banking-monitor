# Banxico SIE reader

The `mbm read-banxico` command reads three official Banco de Mexico (Banxico) SIE series and
writes a CSV file. The command itself does not touch the database, migrations, publication,
or schedules. The daily `Read Banxico indicators` workflow saves that response and publishes
`banxico.json` to the public `datos` branch (ADR 0027, `docs/operations/public-data.md`).

## What it reads

- UDI (`SP68257`), daily, in pesos.
- INPC (`SP1`), monthly index. Dates must be the first day of a month.
- CETES 28 days (`SF43936`), weekly auction yield, in percent.
- A derived 12-month inflation series: `INPC / INPC twelve months before - 1`, rounded once to
  18 decimal places with exact arithmetic. A row is written only when both months exist, so start
  12 months before the first inflation month that you need. The command prints how many it wrote.

Each response title is checked against reviewed accent- and case-insensitive words. If a title
does not match, the whole response is rejected. The three titles returned by the real API on
27 December 2026 are reviewed:

- UDI: `Valor de UDIS`.
- INPC: `IPC Por objeto del gasto ... Nacional I n d i c e   G e n e r a l` (the API spaces out
  the letters of "Indice General"). Similar sibling titles with `Subyacente`, `Alimentos`, or
  `Variacion` are still refused.
- CETES: `Valores gubernamentales ... Resultados de la subasta semanal Tasa de rendimiento ...
  Cetes a 28 días`. Similar sibling titles with a different term, amount, or average are still
  refused.

A value of `N/E` is kept as an empty gap row, never as zero.

## Command

```text
mbm read-banxico --from YYYY-MM --to YYYY-MM --output FILE.csv
    [--response FILE.json] [--save-response FILE.json] [--force]
```

- `--response FILE.json` reads a saved SIE JSON response and needs no token.
- Without `--response`, the command needs `MBM_BANXICO_TOKEN` or `BANXICO_API_KEY` and calls the
  official API over HTTPS. If both are set, `MBM_BANXICO_TOKEN` wins, and an empty or
  whitespace-only `MBM_BANXICO_TOKEN` does not hide `BANXICO_API_KEY`. Blank or whitespace-only
  values mean that the token is not configured. It refuses redirects, sends the token only in the `Bmx-Token` header, and makes
  at most three attempts for 429, 5xx, or transport errors. The token is never printed in the
  CSV, error messages, or settings repr.
- `--save-response FILE.json` writes the exact response bytes (the API bytes on a live call) so
  that `mbm load-official-indicators --banxico-response FILE.json` can read them later. It
  refuses to overwrite an existing file without `--force`, refuses the same path as `--output`
  or as the `--response` input, and writes nothing when the content contains the token.
- A series with an error or without data in the requested months rejects the response.
- With `--response`, `source_url` is empty: the file does not say which address it came from.
- The CSV has these columns: `series_code, series_id, title, date, value, status, source_url,
  response_sha256`, plus rows for `inpc_annual`.
- An existing output file is not overwritten unless `--force` is given.

## Getting a free token

The project owner requests a free token at the official Banxico SIE API page on
`banxico.org.mx` (the SIE API / token request section). Never ask for the token in chat, never
commit it, and never write it in docs, logs, tests, or command output.

Set it locally in the untracked `.env` file using either accepted name:

```text
MBM_BANXICO_TOKEN=
```

or:

```text
BANXICO_API_KEY=
```

The daily `Read Banxico indicators` workflow uses a GitHub `production` environment secret named
`BANXICO_API_KEY` (see `docs/operations/public-data.md` for how to add it by hand). When it is
missing, the workflow warns and skips publication without changing `banxico.json`. Locally,
either accepted variable name works.

## Checked with a real response (27 December 2026)

The real response was checked locally and compared with a small fixture in
`tests/fixtures/banxico/banxico_sie_real_sample.json`. These values were compared with Banxico's
public web page and were equal:

| Series | Date | Value in response | Public web page |
| --- | --- | --- | --- |
| UDI | 2026-12-27 | 9.000216 | 9.000216 |
| CETES 28 days | 2026-12-24 | 6.35% | 6.35% |
| Annual inflation | 2026-11 | 3.8774580251673735% | 3.88% |
| Annual inflation | 2022-01 | 7.0701388258778695% | 7.07% |

The response's 2022 values of UDI (2022-01-01, 7.108676) and CETES 28 days (2022-01-06, 5.51%)
come from the API response and were not compared with the public web page: the page answered
empty or asked to wait.

The response also matched the reviewed titles, covered UDI from 2021-01-01 through 2026-12-31
(including days after the download day), INPC through 2026-11, and CETES through 2026-12-24. It
had no `N/E` values. On 2026-12-27 the response was loaded in a local database: 2,633 rows, and a
second load changed nothing. The production load of 28 December 2026 (UTC)
took its rows from January 2022 on: 2,204 rows.

## Still to check

- The 2022 values of UDI and CETES against the public web page. They come from the API response
  only; the page answered empty or asked to wait.
- A live request from a laptop with the real token. The local checks used the saved response.
- Empty ranges and `N/E` gaps in a real response. The saved response has no `N/E` values.
