# Public data files

Three small public files are refreshed by GitHub Actions and read by the static site:

- `tasas.json` is refreshed every day by `Read savings rates`.
- `banxico.json` is refreshed every day by `Read Banxico indicators`.
- `tarjetas.json` is refreshed weekly by `Read Banxico credit cards`; see
  `docs/operations/banxico-cards-public.md`.

All files are published in the orphan branch `datos` of this repository. The branch holds
only `tasas.json`, `banxico.json`, `tarjetas.json`, `cambios-tarjetas.json`, and a short
`README.md`. They are ordinary public data: they contain no personal data, database
credentials, or API tokens. The raw Banxico response and CSV are never uploaded or published;
only the built JSON files are.

Public URLs:

- https://raw.githubusercontent.com/daardavid/mexican-banking-monitor/datos/tasas.json
- https://raw.githubusercontent.com/daardavid/mexican-banking-monitor/datos/banxico.json
- https://raw.githubusercontent.com/daardavid/mexican-banking-monitor/datos/tarjetas.json
- https://raw.githubusercontent.com/daardavid/mexican-banking-monitor/datos/cambios-tarjetas.json

## Commands

```text
mbm read-savings-rates --output rates.json --state state.json
mbm export-public-rates --rates rates.json --output tasas.json
mbm read-banxico --from 2021-01 --to YYYY-MM --output banxico.csv --save-response response.json
mbm export-public-banxico --response response.json --read-on YYYY-MM-DD --output banxico.json
mbm download-banxico-cards --output cards
mbm read-banxico-cards --files cards --output tarjetas.csv
mbm export-public-cards --cards tarjetas.csv --output tarjetas.json [--force]
mbm check-public-data --kind tasas|banxico|tarjetas --new FILE [--current FILE]
```

`export-public-rates` validates `rates.json` and removes `cita`; all other fields and the JSON
format match the site contract. `export-public-banxico` strictly parses the saved official
response with the existing Banxico reader, builds the exact site contract (UDI from 60 days
before the read date to the last published day, CETES 28 days and annual inflation since
January 2022, two decimals half-even for inflation, official table URLs, response `sha256`,
and `leido_en`), and writes atomically. An invalid input writes nothing.

`check-public-data` is the last gate before publication. It validates the strict contract,
checks that read dates are not in the future, and for tasas checks official https domains from
`config/savings_rates.yml`, `0 < rate <= 20`, and `vence_el <= leida_el + 10 days` (as well as
`vence_el >= leida_el`). For banxico it also checks that the new read date is not older than
the current file, that no series last date goes backwards, that UDI covers today in Mexico
City, that overlapping UDI and CETES values equal the current file, that day-to-day UDI
changes stay below 1%, and that files stay below 1 MB. Any failure exits non-zero with a
clear message. The workflow script runs this gate before touching the `datos` branch.

## Workflows

- `read-savings-rates.yml` runs every day at 14:17 UTC and by `workflow_dispatch`. Its `read`
  job downloads the state of the newest reading on `main`, reads the configured public pages, writes
  `rates.json`, `state.json`, `reading.json`, and the drop report, exports `tasas.json`, and
  uploads the `savings-rates` artifact. Its `publish` job runs only from `main` in the
  non-fork repository, has `contents: write` only at job level, and uses no secrets. Its
  `report-drops` job also needs only the read job, has `issues: write` and `contents: read`,
  and keeps one GitHub issue for products that stopped publishing.
- `read-banxico.yml` runs daily at 13:41 UTC and by `workflow_dispatch`. Its `read` job runs
  only from `main` in the GitHub environment `production`, names no other secret of that
  environment, and uses `BANXICO_API_KEY` only in the step that checks whether it is present
  and in the one step that calls `mbm read-banxico --save-response`; the request covers
  January 2021 through the end of next month so that UDI days published in advance are
  included. It exports and uploads only `banxico.json` as the `banxico` artifact. Its
  `publish` job has `contents: write` only at job level and uses no secrets.

`read-banxico-cards.yml` runs weekly on Wednesdays at 15:23 UTC and by `workflow_dispatch`;
its scheduled runs stay off until repository variable `AUTO_CARDS` equals `on`, and manual
runs publish only when the boolean `publish` input is checked. All three workflows share the
concurrency group `public-data` with `cancel-in-progress: false`.
The shared script `scripts/publish_public_data.sh` takes the file that the workflow downloaded, gets the
current file from branch `datos` (a missing branch is created as an orphan branch on the
first publication; any other fetch failure stops), runs `mbm check-public-data`, replaces
only its own file (and for tarjetas writes the same-month history in the same commit), commits
as `github-actions[bot]`, and pushes only to `datos` without force. If a push is rejected it
fetches once and retries once; a conflict fails for review.
Top-level permissions remain read-only and there are no `pull_request` or
`pull_request_target` triggers. If `BANXICO_API_KEY` is missing, the `read` job prints a
`::warning::` naming the secret and where to add it, finishes successfully, and the `publish`
job is skipped; nothing changes.

## Adding the Banxico secret

The owner adds the free Banxico SIE API token by hand in GitHub:

1. Open the repository on GitHub.
2. Go to **Settings > Environments > production > Environment secrets**. This value wins over
   a repository secret with the same name.
3. Name it `BANXICO_API_KEY` and paste the official token.
4. Do not commit the token, put it in docs or logs, or print it. The workflow emits a
   warning and skips publication until the secret exists.

## When Banxico changes a past value

The daily run fails, GitHub notifies the owner, and `banxico.json` stays as it was. Compare the
date and both values in the log with Banxico's page. If Banxico really changed it, run
`Read Banxico indicators` by hand once with **accept_revisions** checked.

## Pausing publication

Disable the workflow on GitHub under **Actions**, select the workflow (`Read savings rates`
or `Read Banxico indicators`), and choose **Disable workflow**. To pause both, disable both.
The existing `datos` files remain published and unchanged. Re-enable the workflow to resume;
the next successful run publishes a new commit on `datos`. Removing the schedule trigger in a
reviewed change is the alternative if the schedule itself must be removed.
