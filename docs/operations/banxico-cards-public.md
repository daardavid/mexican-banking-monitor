# Public Banxico credit cards file

The monitor publishes `tarjetas.json`, the Banco de Mexico credit card comparison, on the
public `datos` branch. The file has one entry per card with `group`, `name`, `fee`, `cat`,
and `url`, plus the source, `data_month`, `generado`, and the six group labels. Amounts and
CAT values are strings; CAT is an exact decimal. The public URL is
`https://raw.githubusercontent.com/daardavid/mexican-banking-monitor/datos/tarjetas.json`.

## Commands

```text
mbm download-banxico-cards --output cards
mbm read-banxico-cards --files cards --output tarjetas.csv
mbm export-public-cards --cards tarjetas.csv --output tarjetas.json [--force]
mbm check-public-data --kind tarjetas --new tarjetas.json [--current current.json]
```

`download-banxico-cards` downloads the six official PDFs from
`https://www.banxico.org.mx/tarjetascat/` with the repository HTTP client and the generic
user agent. File names are percent-encoded in the URL and saved with the decoded name the
reader expects. There is a 1.5 second pause between requests and each PDF is limited to
5 MB. Every file must arrive, start with `%PDF-`, and have an `application/pdf` content
type. On any failure the command exits 1 and leaves no partial output folder.

`export-public-cards` reads only the CSV produced by `read-banxico-cards`. It validates every
row like the site builder (same keys, group order, labels, positions, fees, CAT, URLs, and
data month), adds `generado` as today's date in Mexico City, and removes the internal
`guardado_en_monitor` key. It writes atomically. If the output exists it needs `--force`.
Inputs must be regular files under 1 MB; symlinks, duplicate JSON keys, NaN, and unknown keys
are rejected.

## Publication gate

`check-public-data --kind tarjetas` is the last gate. It exits non-zero with a clear reason
when any rule fails:

- Contract: all six groups have at least one card, one valid `data_month`, not in the future,
  not older than 24 months, and not older than the current file's `data_month`.
- Cards: no repeated `(group, name)`; CAT is a decimal string greater than 0 and at most 5000
  with at most one decimal place; fee is a whole peso from 0 to 50000; URL is `http` or
  `https` without credentials.
- Counts against the current file: each group keeps at least 60% of its cards and the total
  keeps at least 75%.
- Same `data_month`: changes are allowed, but at most 30% of the cards present in both files
  may change CAT or fee.
- Newer `data_month`: the median absolute CAT change of shared cards is at most 15 points,
  and at least 50% of the current cards are still present by `(group, name)`.

The limits are named constants in `src/mx_bank_monitor/ingestion/public_data.py`. The gate
also rejects symbolic links, files of 1 MB or more, NaN, duplicate JSON keys, and unknown
keys.

When a new file equals the current file except for `generado`, publication is skipped and
the current file keeps its `generado`, so the branch receives no empty commit. For an
accepted same-month correction, every changed value is appended to `cambios-tarjetas.json`
with `detectado`, `data_month`, `group`, `name`, `campo`, `antes`, and `ahora`; only the
newest 500 entries are kept. The history file is written in the same commit as
`tarjetas.json`.

## Workflow

`read-banxico-cards.yml` runs on manual dispatch and on Wednesdays at 15:23 UTC. The `read`
job downloads the PDFs, writes the CSV, exports `tarjetas.json`, and uploads it as the
`banxico-cards` artifact. The `publish` job downloads the artifact and runs
`scripts/publish_public_data.sh tarjetas`. Scheduled runs are off after merge until the
repository variable `AUTO_CARDS` is set to `on`; manual runs publish only when the
`publish` input is checked. The workflow uses no secret other than the automatic
`github.token`, and only the publish job has `contents: write`.

If Banxico publishes an edition that really changes more than these limits, the job keeps the old
file. After comparing it with the PDFs, run the workflow by hand with `publish` and
`accept_revisions`: that skips only the comparison limits, never the format, date, or range checks.
