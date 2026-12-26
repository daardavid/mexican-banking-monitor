# ADR 0022: Multi-regulator readiness review

- Status: Accepted
- Date: 2026-12-26

## Context

Roadmap PR36 (`docs/multi-regulator-readiness-review`) tests whether Regulatory Data Core v1 can
accept a second regulator without implementing a real second regulator, another country, insurance,
multi-currency production support, or a plugin framework.

The repository currently serves Mexico / banca multiple from CNBV (`cnbv_portfolio`). Before
considering any future expansion, we need concrete evidence of which core parts already work
unchanged for a second regulator, which parts are tied to CNBV, and whether each tie is a
deliberate scope boundary or technical debt.

## What was tested and the result

We built a test-only fictitious adapter in `tests/synthetic_regulator.py` and an integration suite
in `tests/test_multi_regulator_readiness.py` against a disposable database migrated with the
existing `supabase/migrations/` files (zero migration changes, zero disabled triggers):

- Regulator `synth_reg` (country `MX`, fictitious names), source `synth_monthly_return`,
  registration type `synth_institution_code`, and a semicolon-delimited in-memory CSV with its own
  layout and codes, reporting exact `Decimal` amounts in `MXN`.
- Existing CNBV reviewed definitions and two months of CNBV synthetic facts (`202605`, `202606`)
  were loaded first with the existing test helpers; then `synth_reg` facts were added to the same
  database, mapped to the existing canonical concepts `gross_loans` and `traditional_deposits`
  under `individual_legal_entity`.
- Verified end-to-end:
  - synthetic facts appear in both `semantic.canonical_observations_v1` and
    `semantic.canonical_observations_v2` with identical results;
  - `calculate_metric` for `loans_to_deposits` computes exact `Decimal` values for banks from both
    regulators while excluding `banca_multiple_total`;
  - lineage in `public.regulatory_bank_metrics_v1` names each regulator's `source_code`,
    `registration_code`, `source_concept_code`, `source_url`, `source_sha256`, and `source_locator`,
    and the synthetic artifact verifies in `LocalArtifactStore`;
  - `publish_bank_metrics` publishes rows from both regulators for `anon` reads;
  - revoking a synthetic fact via `record_human_decision` withdraws only that bank and month;
  - reloading the same synthetic CSV ends as `no_change` and inserts no duplicate definitions,
    releases, artifacts, facts, review decisions, or metric observations;
  - full snapshots of CNBV definitions, facts, canonical observations, metric observations, and
    published rows (including `published_at`) remain identical throughout;
  - two regulators can use the exact same `registration_code` (`"040012"`) and regulatory
    `external_code` (`"40100185"`, `"40100085"`) without colliding or mixing facts or metrics.

### What the test does not prove

The synthetic adapter writes its definitions, run, release, facts, and decisions with its own SQL in
`tests/synthetic_regulator.py`. The schema and its triggers, the canonical views, the artifact store, the
metric engine, the review decisions, and publication are the real ones. The YAML configuration,
`publish_definitions`, and the ingestion writers are not used, because they accept only CNBV (see the
table). So the roadmap acceptance, a second source "by adding adapter, concepts, and mappings only", holds
for the database core and not yet for configuration, publication of definitions, and ingestion.

CNBV rows stay identical only while the two regulators report different banks. If both report the same bank,
concept, scope, and month, the metric engine finds two values, blocks the calculation as
`ambiguous_input`, and the public rows of that bank and month are withdrawn. Blocking is correct: a rule of
precedence between sources is a methodology decision.

### Result and the single code change required

One real obstacle blocked the metric engine: `src/mx_bank_monitor/persistence/metric_runs.py`
selected subject banks by requiring `registration_type = 'cnbv_institution_code'`, so institutions
registered under any other regulator were never calculated.

This PR fixes that obstacle in `src/mx_bank_monitor/persistence/metric_runs.py` (with the tuple
`AGGREGATE_REGISTRATION_TYPES = (AGGREGATE_REGISTRATION_TYPE,)` added next to
`AGGREGATE_REGISTRATION_TYPE` in `src/mx_bank_monitor/persistence/regulatory_slice.py`). Subject
selection now excludes published aggregates by registration type, both for the banks of a month and for the first
month with a base value that yearly growth needs (ADR 0019), including any institution that
holds both an aggregate registration and a bank registration in the same month. CNBV behavior is
unchanged (`banca_multiple_total` still receives no metric observations), covered by
`tests/test_metric_engine.py`. `tests/test_multi_regulator_readiness.py` covers months that only the second
regulator opens and the first month of growth.

The selection has no perimeter yet: every bank is expected in every month that any bank opens. Two systems
with different months in one database would therefore fill the quality queue with false `missing_input`
gaps, in all metrics. A test records this behavior.

## Gaps found in the repository

Every gap below was directly observed in the inspected source files. No gap was found in the SQL
migrations.

| File | What blocks a second regulator | Deliberate limit or debt | Smallest change to remove it |
| --- | --- | --- | --- |
| `src/mx_bank_monitor/config/models.py` | `ConfigBundle.validate_cross_references` rejects any source whose `regulator_code != "cnbv"`, `country != "MX"`, or `sector != "banca_multiple"`, and any institution whose `country != "MX"`. YAML also has no regulator definition block (name and country). | Deliberate limit of current v1 product scope. | Add a reviewed regulators definition block in YAML and validate source/institution references against it instead of fixed `"cnbv"`, `"MX"`, and `"banca_multiple"` literals. |
| `src/mx_bank_monitor/persistence/definitions.py` | Hardcodes `_REGULATOR = ("cnbv", "Comisión Nacional Bancaria y de Valores", "MX")`, rejects sources whose `regulator_code` differs, and writes that single `regulator_id` onto every institution registration. `_UNITS` also hardcodes only `MXN` and `ratio`. | Debt for `_REGULATOR` and single `regulator_id` routing; deliberate limit for `_UNITS` while multi-currency is deferred. | Publish regulators from the reviewed YAML registry as a `dict[str, UUID]` and look up `regulators[source.regulator_code]` and `regulators[item.regulator_code]` per source and registration. |
| `src/mx_bank_monitor/persistence/regulatory_slice.py` | `ingest_regulatory_slice` and its helpers hardcode CNBV constants (`PARSER_KEY`, `POLICY_KEY`, `REGISTRATION_TYPE`, `AGGREGATE_REGISTRATION_TYPE`, `UNIT_CODE = "MXN"`, `SCOPE_BY_SALDO`, `_HISTORICAL_ROLE`), `WINDOW_INSTITUTIONS`, `THREE_PERIOD_SELECTION`, `parse_three_period_slice`, and CNBV catalog checks. (Also hosts `AGGREGATE_REGISTRATION_TYPES`, which another regulator with aggregates would need to extend.) | Deliberate limit of the CNBV vertical slice; lack of a shared ingestion writer is minor debt once a second source exists. | Extract generic run, release/artifact cataloging, fact persistence, and policy acceptance helpers parameterized by source metadata, unit code, and parsed rows; move `AGGREGATE_REGISTRATION_TYPES` (or an entity-role flag) when another aggregate type is needed. |
| `src/mx_bank_monitor/persistence/backfill.py` | Hardcodes `PARSER_KEY = "cnbv_period_window"`, `_HISTORICAL_ROLE`, CNBV `parse_period_window` / `validate_periods` (`MIN_BACKFILL_PERIOD = "202201"`), CNBV-shaped missing-combination details (`entidad`, `idconcepto`, `saldo`), and private CNBV helpers in `regulatory_slice`. | Deliberate limit of the CNBV backfill runner (ADR 0016). | Parameterize the window parser and per-period persistence callback per source when a second backfilled source is approved. |
| `src/mx_bank_monitor/persistence/backfill_report.py` | Hardcodes `_SUPPORTED_SOURCE = "cnbv_portfolio"`, CNBV `WINDOW_INSTITUTIONS`, `WINDOW_CONCEPTS`, `WINDOW_SECTOR`, `REQUIRED_SALDO_CODES`, `REGISTRATION_TYPES`, `SCOPE_BY_SALDO`, `UNIT_CODE = "MXN"`, and CNBV-specific Markdown headers (`Entidad`, `Concepto`, `Saldo`). | Deliberate limit of the CNBV backfill QA report. | Pass a per-source report specification (source code, registration types, unit, expected combinations, and row hasher) into `build_backfill_report`. |
| `src/mx_bank_monitor/cli.py` | `ingest-cnbv-slice` hardcodes `cnbv_portfolio`, `CnbvPortfolioAdapter`, and `cnbv_ssl_context()`. `_validate_backfill_window` rejects any `--source` other than `"cnbv_portfolio"`, blocking `backfill` and `backfill-report`; `backfill` also hardcodes `CnbvPortfolioAdapter` and `cnbv_ssl_context()`. | Deliberate limit while `cnbv_portfolio` is the only active source. | Dispatch `--source` through a small dict keyed by `source.adapter_key` (or add a dedicated command) when a second source is implemented. |
| `config/metrics.yml` | `loans_market_share` and `deposits_market_share` pin their `denominator` to `institution_code: banca_multiple_total` (a CNBV-published Mexican banking system total). With another regulator's banks in the same database, `calculate_metric` would divide them by CNBV's total or report them as missing inputs in CNBV months. | Deliberate limit for single-system Mexico banca multiple; debt if banks from distinct banking systems coexist. | Declare an explicit subject perimeter (for example regulator or cohort filter) on system-denominator metrics before calculating market share across multiple regulators. |
| `config/concepts.yml` | Canonical concepts (`gross_loans`, `traditional_deposits`, `net_income_ytd`) pin `canonical_unit_code: MXN`, and `semantic.canonical_observations_v1/v2` require exact unit equality with `transformation_key is null`. | Deliberate limit (multi-currency and unit transformations are explicitly deferred in ADR 0008, ADR 0009, and roadmap Section 13). | Add a reviewed unit transformation registry for scale conversions (such as MXN thousands to MXN), or currency-aware canonical concepts / explicit FX rules if a non-MXN regulator is ever approved. |
| `src/mx_bank_monitor/dashboard/app.py` and `src/mx_bank_monitor/dashboard/data.py` | `app.py` hardcodes the CNBV attribution caption (`"Indicadores calculados con datos públicos de la CNBV..."`). `data.py` hardcodes `America/Mexico_City` timestamps, CNBV/Spanish label maps (with code fallbacks), and a single-system `market_share_coverage_sentence`. The lineage table does not display `source_code`. | Deliberate limit of the Mexican Spanish dashboard. | Generalize the caption or derive source attribution from published row `inputs`, show `source_code` in the lineage table, and add a regulator/source filter if multi-regulator series are ever displayed together. |
| `src/mx_bank_monitor/persistence/metric_runs.py` | A metric version has no subject perimeter: any institution without an aggregate registration is an expected bank in every month opened by any bank, so banks of two systems produce false gaps for each other. Any registration type that is not in `AGGREGATE_REGISTRATION_TYPES` counts as a bank. | Debt if a second system coexists; no effect with one. | Declare the subject perimeter in the metric definition, and classify each new registration type as bank or aggregate before it is published. |
| `semantic.canonical_observations_v2` and `metric_runs.py` | Two sources that report the same bank, concept, scope, and month give two canonical values. The engine blocks them as `ambiguous_input` and the public rows are withdrawn. | Deliberate: there is no silent precedence. | Approve a precedence rule between sources before a second source maps a concept of a covered bank. |
| `.github/workflows/load-cnbv-history.yml` and `refresh.yml` | The workflows load only `cnbv_portfolio`. | Deliberate limit while it is the only active source. | Add a source input or a second workflow. |
| `config/analytics.yml` and `src/mx_bank_monitor/domain/rankings.py`, `alerts.py` | Rankings order every covered bank of a metric together, and the missing-value alert compares a bank with every other covered bank. Neither knows the regulator, so banks of two systems would share one ranking and one coverage count. Percentiles and ratio drivers use one bank only and are not affected. | Deliberate limit for single-system Mexico banca multiple. | Add the same explicit subject perimeter as for market share to the ranking and alert definitions (new definition versions). |

## Parts that needed no change

- **Database schema and migrations (`supabase/migrations/`)**: all 14 migrations worked unchanged.
  `evidence` (`regulators`, `sources`, `source_definition_versions`, `source_releases`,
  `source_artifacts`), `registry` (`institutions`, `institution_definition_versions`,
  `regulatory_registrations`, `regulatory_concepts`, `regulatory_concept_scopes`,
  `reporting_scopes`, `measurement_units`), `audit` (`ingestion_runs`, `ingestion_run_artifacts`,
  `review_decisions`, `effective_review_decisions`, `quality_issues`, `quality_issue_resolutions`),
  `reported.reported_facts`, `semantic` (`canonical_concepts`, `concept_mappings`,
  `concept_mapping_versions`, `canonical_observations_v1`, `canonical_observations_v2`),
  `metrics` (all 6 tables and triggers), `serving` (`current_observed_facts`,
  `current_publishable_facts`, `current_publishable_facts_v2`, `current_metric_observations`,
  `current_metric_observations_v2`, `publishable_bank_metrics_v1`, `publishable_bank_metrics_v2`,
  withdrawal triggers), and `public.regulatory_bank_metrics_v1` (with RLS and grants) already scope
  registrations by `regulator_id` and concepts/releases/runs/facts by `source_id`.
- **`src/mx_bank_monitor/ingestion/artifacts.py`**: `ArtifactPayload` and `LocalArtifactStore`
  stored, reused, and verified the synthetic artifact with zero changes.
- **`src/mx_bank_monitor/ingestion/discovery.py`**: `DiscoveredArtifact`, `DiscoveredRelease`,
  `CsvTextStructure`, `HttpObservation`, `ValidatedArtifact`, `ObservedRelease`,
  `PriorFamilyState`, `classify_release`, and `artifact_set_identity_hash` classified the synthetic
  release and its unchanged reload with zero changes.
- **`src/mx_bank_monitor/persistence/definitions.py` (hashing helpers)**: `canonical_json` and
  `definition_hash` are generic and were reused directly.
- **`src/mx_bank_monitor/persistence/regulatory_slice.py` (`record_human_decision`)**: generic and
  reused directly to revoke synthetic facts.
- **`src/mx_bank_monitor/persistence/quality_issues.py`**: fully generic (no regulator or CNBV
  constants).
- **`src/mx_bank_monitor/domain/metric_engine.py`**: `METRIC_IMPLEMENTATIONS` and
  `round_half_even` are pure exact `Decimal`/`Fraction` arithmetic with zero regulator coupling.
- **`src/mx_bank_monitor/persistence/public_metrics.py`**: `publish_bank_metrics` published and
  withdrew rows from both regulators atomically with zero changes.

## Decision

**Do not generalize the core now.** The database core, artifact storage, release discovery
classification, review decisions, metric calculation (after the `metric_runs.py` fix), and public
serving layer accept a second regulator with other banks without a migration. Configuration, publication
of definitions, ingestion, and the subject perimeter of the metrics are not ready. Adding a plugin framework, abstract adapter
hierarchy, or multi-currency layer before a real second regulator exists would add complexity
without concrete source evidence.

Before a real second regulator is added, all of the following must be true:

1. **Explicit product decision**: approve expanding scope beyond CNBV / Mexico banca multiple
   (including country, sector, and currency boundaries).
2. **Comparability and methodology review**: review the new regulator's source concepts, reporting
   scopes, units, accounting criteria, comparability classes (`EXACT` vs `HARMONIZED` vs `PROXY`),
   and the precedence between sources if both report the same bank.
3. **One focused PR for configuration and the definitions publisher**: add a reviewed regulator
   registry to YAML, update `config/models.py` cross-validation, and update
   `persistence/definitions.py` to publish multiple regulators before implementing the new
   regulator's adapter, mappings, and CLI command.
4. **A subject perimeter in the metric, ranking, and alert definitions**, and every new registration type
   classified as bank or aggregate, so that two systems do not open false gaps for each other or share a
   ranking.

## Consequences

- Mexico / banca multiple operations continue unchanged with zero new migrations and zero
  speculative abstractions.
- `tests/synthetic_regulator.py` and `tests/test_multi_regulator_readiness.py` keep multi-regulator
  core compatibility verified in CI whenever the database integration suite runs.
- `metric_runs.py` no longer depends on `cnbv_institution_code`, while preserving exact exclusion
  of `banca_multiple_total` and any dual-registered institution.
