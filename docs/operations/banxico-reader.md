# Banxico SIE reader

The `mbm read-banxico` command reads three official Banco de Mexico (Banxico) SIE series and
writes a CSV file. It does not touch the database, migrations, publication, or schedules.

## What it reads

- UDI (`SP68257`), daily, in pesos.
- INPC (`SP1`), monthly index. Dates must be the first day of a month.
- CETES 28 days (`SF43936`), weekly auction yield, in percent.
- A derived 12-month inflation series: `INPC / INPC twelve months before - 1`, rounded once to
  18 decimal places with exact arithmetic. A row is written only when both months exist, so start
  12 months before the first inflation month that you need. The command prints how many it wrote.

Each response title is checked against reviewed accent- and case-insensitive words. If a title
does not match, the whole response is rejected. A value of `N/E` is kept as an empty gap row,
never as zero.

## Command

```text
mbm read-banxico --from YYYY-MM --to YYYY-MM --output FILE.csv [--response FILE.json] [--force]
```

- `--response FILE.json` reads a saved SIE JSON response and needs no token.
- Without `--response`, the command needs `MBM_BANXICO_TOKEN` and calls the official API over
  HTTPS. It refuses redirects, sends the token only in the `Bmx-Token` header, and makes
  at most three attempts for 429, 5xx, or transport errors.
- A series with an error or without data in the requested months rejects the response.
- With `--response`, `source_url` is empty: the file does not say which address it came from.
- The CSV has these columns: `series_code, series_id, title, date, value, status, source_url,
  response_sha256`, plus rows for `inpc_annual`.
- An existing output file is not overwritten unless `--force` is given.

## Getting a free token

The project owner requests a free token at the official Banxico SIE API page on
`banxico.org.mx` (the SIE API / token request section). Never ask for the token in chat, never
commit it, and never write it in docs, logs, tests, or command output.

Set it locally in the untracked `.env` file:

```text
MBM_BANXICO_TOKEN=
```

Or store it as a GitHub secret named `MBM_BANXICO_TOKEN` for a workflow that needs it. No
workflow uses it yet.

## Still to check with a real token

- The three titles that the API returns. The ids were checked on the public SIE site (`SF43936` is
  the yield of the weekly 28-day auction), but the API may use longer titles. An unexpected title
  rejects the response, and then the accepted words need a reviewed change.
- A sample value for each series against the public SIE web page.
- The requested date window, empty ranges, and `N/E` gaps in a real response.
