# Mexico Banking Monitor

[![CI](https://github.com/daardavid/mexican-banking-monitor/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/daardavid/mexican-banking-monitor/actions/workflows/ci.yml)

An auditable data pipeline for Mexico's regulated banking system. It turns official CNBV and Banxico
publications into comparable figures for every bank, and keeps the source file, the calculation
version, and the review history behind each calculated bank metric.

## Why this project exists

Public regulatory data is valuable but operationally awkward: releases arrive on different dates,
files are overwritten or revised, labels change, result statements are often year-to-date, and legal
entities do not always match consumer brands. This project treats those details as part of the
analysis rather than hiding them behind charts.

## What it covers

| Area | Data | Source |
| --- | --- | --- |
| Banks (banca múltiple), monthly from January 2022 | Loans to deposits, loan and deposit market share, 12-month loan and deposit growth, delinquency (IMOR), ROA, ROE | CNBV historical series |
| Bank capital, monthly from January 2022 | ICAP | CNBV capital tables and bulletins |
| SOFIPOs | NICAP and financial indicators | CNBV |
| Reference rates and prices | CETES 28 days, UDI, INPC, and annual inflation | Banxico SIE |
| Savings products | Advertised rates that pass the automatic evidence rules | Official pages of each institution |
| Credit cards | Comparison of classic, basic, gold, and platinum cards | Banxico comparison PDFs |

Not every metric starts in January 2022: 12-month growth needs a base month one year
earlier, and ROA and ROE start in January 2024. The IMOR, ROA, and ROE calculations were
checked against the CNBV's own figures; see the [delinquency](docs/qa/cnbv-delinquency.md) and
[profitability](docs/qa/cnbv-profitability.md) evidence for the method and the periods covered.

## How it works

```text
CNBV bank files -> ingestion -> reported facts -> metric engine -> public metrics table ------> dashboard
                                      \-> review decisions and quality issues                       ^
CNBV capital, SOFIPO, Banxico -> verified readers -> official indicators -> public indicators table-/

Official sources -> scheduled readers -> safety checks -> JSON files on the `datos` branch -> website
```

- A modular Python monolith backed by PostgreSQL/Supabase. Formulas do not depend on HTTP, the
  database, or Streamlit.
- Exact source files are identified by their SHA-256 hash and kept in private storage, outside the
  relational database.
- Amounts and ratios use exact decimals, never floating point.
- Facts are append-only. A revised value waits for a human decision instead of replacing the old one.
- When a source, an identity, or a method is ambiguous, the value is not published. There is no silent
  fallback.
- Definitions of institutions, concepts, mappings, and metrics are versioned YAML in
  [`config/`](config/README.md).

Design decisions are recorded in [`docs/adr/`](docs/adr/). The original plan is the
[Regulatory Data Core v1 roadmap](docs/roadmap/regulatory-data-core-v1.md), which is complete.

## Public data

GitHub Actions publishes small JSON files on the
[`datos` branch](https://github.com/daardavid/mexican-banking-monitor/tree/datos). They contain no
personal data or credentials, and each one must pass `mbm check-public-data` before it replaces the
previous version.

| File | Content | Schedule |
| --- | --- | --- |
| `banxico.json` | UDI, CETES 28 days, and annual inflation | Daily |
| `tasas.json` | Advertised savings rates | Weekly |
| `tarjetas.json` | Credit card comparison | Weekly |
| `salud.json` | Capital and delinquency of banks and SOFIPOs | Weekly |

A file appears on the branch after its first publication. Scheduled runs can start several hours late.
Formats and safety rules are in [public data](docs/operations/public-data.md),
[bank health](docs/operations/bank-health.md), and
[credit cards](docs/operations/banxico-cards-public.md).

[Lupaclara](https://lupaclara.pages.dev), a website in Spanish for savers in Mexico, uses these data.

## Getting started

Requirements: Git and [uv](https://docs.astral.sh/uv/) 0.12.6. No credentials are needed to validate
the configuration or run the tests.

```bash
git clone https://github.com/daardavid/mexican-banking-monitor.git
cd mexican-banking-monitor
uv python install 3.12.14
uv sync --locked --all-groups
uv run --no-sync mbm validate-config
uv run --no-sync pytest
```

On Windows, `.\scripts\bootstrap.ps1` does the same setup and creates `.env` from
[`.env.example`](.env.example). Tests that need PostgreSQL are skipped unless
`MBM_TEST_DATABASE_ADMIN_URL` names a disposable local database.

### Dashboard

The Streamlit dashboard is in Spanish and runs locally; there is no hosted version. It needs
`MBM_SUPABASE_URL` and `MBM_SUPABASE_PUBLISHABLE_KEY` in `.env`:

```bash
uv run --no-sync streamlit run src/mx_bank_monitor/dashboard/app.py
```

### Command line

`uv run --no-sync mbm --help` lists every command. The main groups are:

| Task | Commands |
| --- | --- |
| Check the setup | `doctor`, `validate-config` |
| Load CNBV months | `closed-months`, `backfill`, `backfill-report`, `undo-load` |
| Calculate and publish | `publish-definitions`, `calculate-metrics`, `publish-metrics` |
| Review data | `review-fact`, `flag-fact`, `list-issues`, `resolve-issue` |
| Official indicators | `read-cnbv-capital`, `read-cnbv-sofipo`, `read-banxico`, `load-official-indicators`, `publish-official-indicators` |
| Public files | `read-savings-rates`, `read-banxico-cards`, `export-public-*`, `check-public-data` |

`mbm doctor --database` is a read-only check of the database connection. It never runs or repairs
migrations.

## Repository layout

| Path | Content |
| --- | --- |
| `src/mx_bank_monitor/` | Python package and the `mbm` command line |
| `config/` | Versioned editorial definitions |
| `supabase/migrations/` | Forward-only database migrations |
| `.github/workflows/` | CI, scheduled readers, and manual production jobs |
| `docs/` | Decisions, operating guides, and data checks |
| `scripts/` | PowerShell and publication scripts |
| `tests/` | Test suite |

## Contributing

Run the full check before opening a pull request. It runs the linter, type checks, tests, and
configuration validation:

```powershell
.\scripts\check.ps1
```

Start with [AGENTS.md](AGENTS.md) for the project rules and the
[operational contract](docs/operations/operational-contract.md) for migrations and recovery. Work on
more than one computer is described in the [two-laptop workflow](docs/two-laptop-workflow.md).

## Security

- `.env` is ignored by Git and must exist separately on each computer.
- Production secrets belong to the `production` environment in GitHub Actions.
- The dashboard uses only Supabase's publishable key, with read-only access to the public tables.
- The Supabase secret key and the database password are server-side secrets.

## Status

The regulatory core is implemented and holds production data. Loading new CNBV months into the
production database is a manual step. See the
[current-state snapshot](docs/context/current-state.md) for the exact coverage and pending work.

## License

The code is available under the [MIT License](LICENSE). Source data remain subject to the terms of the
institutions that publish them. This is an independent project, not affiliated with the CNBV or
Banxico, and its figures are not financial advice.
