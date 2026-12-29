# ADR 0027: Publication of public data files from the orphan `datos` branch

- Status: Proposed
- Date: 2026-12-28

## Context

The static site reads two small public JSON files: advertised savings rates and Banxico
indicators. Both are build products from public data already read by the monitor. Publishing
them through the production database would mix a static site's public file contract with the
private regulatory data core. Copying files by hand would drift from the weekly and daily
sources. The repository is public, so files on a public branch are already public.

## Decision

- Add `mbm export-public-rates --rates rates.json --output tasas.json`, which validates the
  rates contract and removes `cita`, and
  `mbm export-public-banxico --response FILE.json --read-on YYYY-MM-DD --output banxico.json`,
  which strictly parses a saved official Banxico response with the existing reader and builds
  the exact site contract (UDI from 60 days before the read date to the last published day,
  CETES 28 days and annual inflation since January 2022, two decimals half-even, official
  URLs, response SHA-256, and `leido_en`). Both write atomically and write nothing on error.
- Add `mbm check-public-data --kind tasas|banxico --new FILE [--current FILE]` as the last
  gate. It validates the strict site contract; official https domains from
  `config/savings_rates.yml`, `0 < rate <= 20`, and `vence_el <= leida_el + 10` for tasas;
  read dates not in the future and not older than the current file; Banxico series last dates
  not regressing; UDI covering today in Mexico City; overlapping UDI and CETES values equal
  to the current file; day-to-day UDI changes below 1%; and files under 1 MB.
- Publish the files on an orphan branch `datos` holding only `tasas.json`, `banxico.json`,
  and a `README.md`. GitHub Actions refreshes `tasas.json` daily at 14:17 UTC and
  `banxico.json` daily at 13:41 UTC. `read-savings-rates.yml` exports `tasas.json` after
  reading; `read-banxico.yml` reads `BANXICO_API_KEY` from the `production` environment, only in the
  presence-check step and the single `mbm read-banxico --save-response` step, requests from
  January 2021 through the end of next month, uploads only `banxico.json`, and emits a
  `::warning::` and skips publishing when the secret is missing.
- Both workflows have a `publish` job that needs the read job, runs only from
  `refs/heads/main` in a non-fork repository, has job-level `contents: write` with no
  secrets, and calls one shared `scripts/publish_public_data.sh`. The script checks the new
  file with `check-public-data` against the current file from `datos`, creates the branch as
  orphan on first publication, replaces only its own file, commits as `github-actions[bot]`,
  pushes only to `datos` without force, and fetches once and retries once after a rejected
  push. Top-level permissions stay read-only, both workflows share concurrency group
  `public-data` without cancellation, and neither has `pull_request` or
  `pull_request_target` triggers. Public URLs are
  `https://raw.githubusercontent.com/daardavid/mexican-banking-monitor/datos/tasas.json` and
  `banxico.json`. No database, migration, or private table is involved.

## Consequences

The static site can read stable public URLs without a database or deploy step. A bad or
changed historical value stops publication until reviewed, and a failed check leaves the
published branch unchanged. The owner can pause either workflow in GitHub Actions by hand;
disabling the Banxico workflow or omitting `BANXICO_API_KEY` leaves the existing public file
unchanged. The raw Banxico response and CSV stay out of the public branch and artifacts.

## Rejected alternatives

- Publishing from manual uploads: not reproducible and drifts from the weekly and daily reads.
- Writing public files through Supabase or the private database: unnecessary coupling and
  extra public surface for a static site.
- Force-pushing or rewriting `datos`: loses the public history and hides unexpected changes.
- Uploading the raw Banxico response or CSV: they are inputs, not the public contract, and
  may contain data outside the two published series windows.
