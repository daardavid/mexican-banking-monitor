# Current project state

This file is a compact, replaceable snapshot. It describes the repository as it exists now; it is
not a changelog and does not make the roadmap executable.

## Current baseline

- Repository: `daardavid/mexican-banking-monitor`.
- Approved branch base: updated `main`; feature work uses short-lived branches.
- Product scope: Mexico / banca multiple.
- Approved target: modular Regulatory Data Core v1 with evidence, registry, reported, semantic,
  metrics, audit, serving, and versioned public contracts.
- Stack: CPython 3.12.14, `uv` 0.12.6, PostgreSQL/Supabase, Supabase CLI migrations, GitHub
  Actions, YAML, Ruff, Mypy, Pytest, Streamlit, and Plotly.
- General state: bootstrap/MVP foundation and PR1–PR15 are complete. PR10, PR11, PR13, PR14, and
  PR15 are merged, deployed, and independently verified. PR12 is merged and complete, and its
  production artifact Storage is provisioned and verified. PR15a `feat/review-decision-events` is
  MERGED / COMPLETE; production deployment is COMPLETE / VERIFIED. PR16
  `feat/fact-current-as-of-queries` is MERGED / COMPLETE; production deployment is COMPLETE /
  VERIFIED. PR17 `feat/semantic-mapping-schema` is MERGED / COMPLETE; production deployment
  is COMPLETE / VERIFIED. PR18 `feat/canonical-observation-view` is MERGED / COMPLETE;
  production deployment is COMPLETE / VERIFIED. Production contains
  `semantic.canonical_observations_v1`. PR19 `feat/cnbv-release-discovery` is
  MERGED / COMPLETE. NO PRODUCTION DEPLOYMENT REQUIRED. NO DATABASE MIGRATION. PR20
  `feat/cnbv-three-period-parser` is MERGED / COMPLETE. PR21 `feat/cnbv-regulatory-slice` is
  MERGED / NOT RUN IN PRODUCTION. PR22 `feat/versioned-metric-engine-schema` is MERGED /
  DEPLOYED. PR23 `feat/metric-loans-to-deposits` is MERGED / RUN IN PRODUCTION. PR24
  `feat/quality-review-workflow` is MERGED / DEPLOYED. PR25
  `test/revisions-idempotency-point-in-time` is MERGED / COMPLETE. PR26
  `feat/serving-query-layer` is MERGED / DEPLOYED. PR27
  `feat/dashboard-first-regulatory-slice` is MERGED / COMPLETE. PR28
  `feat/cnbv-backfill-runner` is MERGED / RUN IN PRODUCTION. PR29
  `feat/cnbv-backfill-pilot-13-months` is MERGED / PILOT RUN LOCALLY ONLY. PR30
  `feat/cnbv-historical-mappings-2025-2026` is MERGED / PUBLISHED. PR31
  `feat/cnbv-historical-mappings-2022-2024` is MERGED / PUBLISHED. PR32
  `feat/market-share-metrics` is MERGED / DEPLOYED. PR33
  `feat/growth-and-percentiles` is MERGED / PUBLISHED. PR34
  `feat/comparable-bank-rankings` is MERGED / COMPLETE. PR35
  `feat/banking-alerts-and-drivers` is MERGED / COMPLETE. PR36
  `docs/multi-regulator-readiness-review` is MERGED / COMPLETE. It is the last PR of the ordered roadmap.

## Production data

- The owner approved the first production load. Run `51904481935` of `Load CNBV history` finished on
  26 December 2026 (UTC) for January 2022 to September 2026: 57 months, all `ready`, 1,710 facts, no pending
  decision, and no open issue in the report.
- It calculated 1,044 metric observations without a gap (228 each for `loans_to_deposits`,
  `loans_market_share`, and `deposits_market_share`; 180 each for the two yearly growth metrics) and published
  the same 1,044 rows in `public.regulatory_bank_metrics_v1`.
- The owner approved one load of every bank. Run `52049123996` of `Load CNBV history` finished on 27 December 2026
  (UTC): 39,548 new facts and 17,369 new public rows. `public.regulatory_bank_metrics_v1` now has 18,413 rows of 56
  banks. The earlier 1,044 rows did not change, and all 5,898 IMOR, ROA, and ROE values equal the CNBV's own.
- The owner approved the official indicators. Deployment run `52066906352` applied only
  `20261227010000_official_indicators.sql`. One load from the owner's computer added 9,021 bank capital rows and 19,912
  SOFIPO rows, and published the same 28,933 rows in `public.official_indicators_v1`: capital from January 2022 to
  October 2026, other SOFIPO data to December 2025. The rows equal a separate local load. 24 months of bank capital come
  from a single CNBV file and are marked `single_file`.
- The owner approved one Banxico load. On 28 December 2026 (UTC), from the owner's computer at `8998beb`, it added and
  published 2,204 rows from January 2022: 1,826 UDI (to 31 December 2026), 260 CETES 28 days (to 24 December), 59 INPC and
  59 annual inflation (to November). `public.official_indicators_v1` now has 31,137 rows; the earlier 28,933 did not
  change. The response also holds 2021, which was left out because the approval was from 2022.
- The `rows_sha256` of the 57 months equals the one of a separate local load of the CNBV file.
- Sentences below that call a production table, view, or the Storage bucket empty, or that report zero
  production rows, describe the day of that deployment, before these loads.
- The dashboard is not hosted. It runs locally with the public URL and the publishable key.

## Implemented now

- Installable `mx_bank_monitor` package organized as a modular monolith.
- Settings for local environment and Supabase connectivity, with the database DSN and Supabase
  secret key protected from settings repr.
- CLI commands `mbm validate-config` and `mbm doctor`; `doctor --database` performs a secret-safe,
  read-only connectivity and legacy-schema preflight when `MBM_DATABASE_URL` is configured.
- PostgreSQL connections use an explicit 10-second connect timeout and conservatively disable
  client-side prepared statements for transaction-pooler compatibility.
- Exact domain models/formulas, YTD conversion, cohort helpers, and HTTP artifact validation/hash
  primitives with tests.
- A synchronous, immutable, content-addressed ArtifactStore contract with equivalent local and
  Supabase backends, full SHA-256/byte-length verification, create-only/no-overwrite behavior,
  safe concurrent-writer handling, and bounded ambiguous-upload recovery. Supabase access uses
  direct `httpx` rather than an SDK, and MIME remains catalog metadata rather than content identity.
- Declarative configuration for the private `regulatory-artifacts` bucket and a dedicated manual,
  main-only production provisioning workflow. The workflow shares the production database
  deployment concurrency lock but does not run database migrations or upload artifacts. The
  repository config intentionally sets neither a MIME-type restriction nor an explicit per-bucket
  file-size limit.
- Version-controlled YAML editorial definitions for sources, institutions/cohorts, controlled
  reporting scopes, canonical/source concepts, mappings, and metric metadata, with strict Pydantic
  contracts, duplicate-safe YAML loading, whole-bundle cross-validation, institution
  `definition_version`, canonical Python alias normalization, and same-cohort overlap rejection.
- The deployed PR11 evidence catalog implements stable regulator/source identity, immutable
  source-definition versions, logical releases, exact artifacts, and append-only runtime
  privileges. All five relations are unseeded by design.
- The deployed PR13 audit lifecycle implements private v1 ingestion runs and append-only
  artifact observation attempts in `audit`, with a PostgreSQL-owned lifecycle, terminal
  counters, same-source artifact lineage, restart lineage, and narrow service-role writes. Both
  production tables are empty.
- The deployed PR14 institution-identity schema implements seven empty private registry
  tables: stable institution identity, immutable institution definition versions, effective-dated
  registrations/aliases/cohort memberships, immutable regulatory concepts, and concept/scope
  pairings. No real institution or concept definitions are seeded. Runtime `service_role` is
  SELECT-only. All seven production tables are empty.
- The deployed PR15 reported-fact schema implements `reported.reported_facts`: an append-only
  private exact regulatory fact table with composite source/identity/provenance FKs, database-owned
  SHA-256 locator and fact hashes, instant/duration economic time, raw value plus exact numeric
  parsed value, and append-only revision lineage that allows multiple observed successors. The
  production table currently has zero rows.
- The deployed PR15a review-decision schema implements `audit.review_decisions`: an
  append-only private event log of exactly 11 columns, with the decision vocabulary `ACCEPT`,
  `REJECT`, and `REVOKE`, the actor vocabulary `HUMAN` and `SYSTEM_POLICY`, a mandatory single
  `reason` text column, a strictly monotonic per-fact `(decided_at, review_decision_id)` event
  timeline enforced under a per-fact advisory lock, a `REVOKE` precondition requiring an
  effective `ACCEPT` head event, and audit-only correction lineage constrained to the same fact
  by a composite foreign key with no unique correction-target constraint.
  Review authority is never a mutable status on a reported fact. Effective review state is
  read through the `audit.effective_review_decisions` view and the
  `audit.effective_review_decisions_as_of(timestamptz)` function; a fact with no event is
  pending. PR15a deliberately adds no idempotency or request key, no quality-issue objects, and
  no fact-level current/publishable semantics. Production currently has zero review-decision
  rows, RLS enabled with zero policies, narrow `service_role` privileges, and no PR15a
  SECURITY DEFINER functions.
- The deployed PR16 fact current/as-of query layer implements exactly three ordinary
  `security_invoker` views and two SQL `STABLE` invoker functions:
  `serving.reported_fact_revision_ancestry`, `serving.current_observed_facts`,
  `serving.current_publishable_facts`, `serving.observed_facts_as_of(timestamptz)`, and
  `serving.publishable_facts_as_of(timestamptz)`. There is no PR16 table, materialized view,
  sequence, index, trigger, policy, `serving.current` object, or SECURITY DEFINER function.
  Predecessor lineage authority is `reported.reported_facts.predecessor_reported_fact_id`;
  `fact_key_hash` is not lineage authority, and an identity correction stays on the same
  predecessor lineage. There is no ancestry depth cap. Observed surfaces preserve the terminal
  branches of the stored predecessor forest, so sibling observed branches remain visible and
  review state does not affect observed membership. Current observed semantics are not
  clock-based. The observed contract is exactly 29 columns. As-of graphs require cutoff-visible
  ancestry: `first_observed_at <= cutoff` and every structural ancestor observed by that cutoff.
  Head detection stays inside the cutoff-eligible graph, so a future child does not displace an
  eligible parent and future ancestry cannot leak through the lineage root. A null cutoff
  returns zero rows. Publishable state uses an effective `ACCEPT` from
  `audit.effective_review_decisions`, or from `audit.effective_review_decisions_as_of(cutoff)`
  for as-of queries. The accepted frontier is an accepted fact with no effectively accepted
  proper descendant in the relevant graph. The publishable contract is exactly 32 columns.
  Zero frontier members publish nothing, exactly one frontier member is published, and more
  than one fails closed and publishes nothing for that lineage. Multiple sibling `ACCEPT`
  decisions may coexist. PR16 does not invent a winner from `decided_at`,
  `review_decision_id`, `reported_fact_id`, `first_observed_at`, or `fact_key_hash`, and there
  is no accepted-common-ancestor fallback while competing accepted frontier branches remain.
  At most one publishable frontier member is returned per revision lineage. `service_role` has
  query-only access (`SELECT` on the three views and `EXECUTE` on both functions) and no
  mutation authority. `anon`, `authenticated`, and `PUBLIC` have no access. PR24 deployed `audit.quality_issues` empty. Production has zero reported facts,
  zero review decisions, zero current observed rows, zero current publishable rows, and zero
  as-of query results.
- The deployed PR17 semantic mapping schema is MERGED / COMPLETE; production deployment is
  COMPLETE / VERIFIED. Production contains exactly five empty private tables:
  `semantic.canonical_concepts`, `semantic.canonical_concept_versions`,
  `semantic.canonical_concept_version_scopes`, `semantic.concept_mappings`, and
  `semantic.concept_mapping_versions`. The migration inserts zero seed rows. It creates no view,
  function, trigger, policy, sequence, extension, or standalone index. The PR17 migration did
  not create `semantic.canonical_observations_v1`. Canonical identity invariants
  `data_nature`, `period_kind`, and `canonical_unit_code` live only on
  `semantic.canonical_concepts`: `stock` pairs with `instant`, and `flow_ytd` pairs with
  `duration`. The overlay contract permits overlapping mapping versions, including overlapping
  `active` versions, and chooses the highest `definition_version` among covering versions for
  economic date `d`. A higher `draft`, `review_required`, or `retired` version suppresses an
  older `active` version. The decisive canonical version is the highest stored
  `definition_version`; a mapping pin is usable only when it references that version and its
  lifecycle is `active`. Retirement is explicit: a higher version with `lifecycle = retired`.
  Absence from YAML never means retirement, and current YAML keeps every published canonical
  concept head and mapping head, including a retired head. `PROXY` remains private and must not
  silently become strict or public product data. `NOT_COMPARABLE` is stored negative semantic
  knowledge. Regulatory concept validity is not enforced as a subset of mapping validity. RLS is
  enabled with zero policies. `service_role` is SELECT-only. `anon`, `authenticated`, and
  `PUBLIC` have no access. No canonical definitions are seeded and no mappings are seeded.
  Semantic effectiveness rules remain those frozen in ADR 0008. The
  definitions publisher that this gate required is implemented by PR21.
- The deployed PR18 canonical observation view is MERGED / COMPLETE; production deployment
  is COMPLETE / VERIFIED. Repository migrations: 15. Production migrations: 15.
  Pending production migrations: none. ADR 0009 is Accepted.
  Production contains one private ordinary
  `security_invoker` view, `semantic.canonical_observations_v1`, with exactly 21 columns.
  The sole fact input is `serving.current_publishable_facts`. `institution_id` comes from
  the exact regulatory registration, and that registration must cover `economic_date`.
  The exact regulatory concept must be active and valid at `economic_date`. v1 is
  dimensionless-only: `dimensions = '{}'`. `economic_date` equals `period_end` as the v1
  projection convention. Mapping effectiveness follows ADR 0008. The highest covering
  mapping `definition_version` is decisive before lifecycle. The canonical head is the
  highest stored `definition_version`, independent of lifecycle and date. A stale canonical
  pin fails closed until it is explicitly re-pinned. Allowed private comparability is
  `EXACT`, `HARMONIZED`, and `PROXY`. `NOT_COMPARABLE` is suppressed. A non-null
  `transformation_key` is suppressed. There is no unit conversion. Period kind must match
  exactly. `canonical_value` is an exact unconstrained `numeric` pass-through. Legitimate
  mapping fan-out is preserved. There is no economic-key arbitration, no point-in-time or
  as-of semantic contract, no public contract, and no seeds. PR18 does not implement source discovery, a
  CNBV parser, definitions publishing, a transformation registry, dimensional mapping, a
  metric engine, a quality issue or blocker layer, point-in-time semantic reconstruction,
  or a public serving contract. Real CNBV publication remains gated before PR21 on
  confirmation of the `period_end` convention, registration-period behavior, actual
  dimensional behavior, and source unit behavior. PR22 and PR23 metric layers must fail
  closed on unresolved economic-key collisions. PR24 owns the later quality workflow.
  PR25 owns point-in-time semantics.
- PR19 `feat/cnbv-release-discovery` is MERGED / COMPLETE. It implements `cnbv_portfolio`
  source-config artifact endpoints and the required package `historical_series_data`,
  `concept_catalog`, and `institution_catalog`: the CSV ZIP plus both catalogs.
  XLSX is excluded from the required package. Identity is a source-independent
  observed artifact set with exact role and SHA-256 release identity. Retrieval is
  secure authority-sensitive HTTP: manual redirect authorization before every request,
  verified TLS with certifi and the reviewed GlobalSign intermediate, raw identity
  encoding, bounded downloads, and HTTP observations. The CNBV-specific adapter performs
  structural ZIP and catalog validation and package observation without persistence.
  PR19 required no database migration and no production deployment.
- Serie Histórica Banca Múltiple is exposed as a cumulative package. Current official
  artifact URLs are fixed, and CNBV overwrites those files in place. There is no
  deterministic enumerable monthly release surface. `published_at` is not exposed, and no
  official revision label is exposed, so `revision` and `published_at` remain null. A PR19
  release identity is an exact observed snapshot of the required artifact set, not an
  assertion of an atomic CNBV publication and not an official CNBV revision.
  PR19 live CNBV smoke: PASS. The one-time pre-merge live read-only CNBV smoke passed
  against the exact committed PR19 implementation. The official contacted authority was
  `portafolioinfdoctos.cnbv.gob.mx`. For `concept_catalog`, `institution_catalog`, and
  `historical_series_data`, the smoke observed HTTP 200, structural validation passed,
  and no redirects. No CNBV artifact was persisted. No DB, Supabase, or ArtifactStore
  write occurred. The observed historical ZIP is 68,899,653 bytes. ZIP member
  `sh_datos_40.csv` has an advertised uncompressed size of 584,795,606 bytes. The
  observed release identity is
  `d9d182a99f26b3c37254f345552e43acf5febf85996ffb9ff49d043fef57ae00`. Observed period
  coverage is 200012 through 202607. Apr 2026, May 2026, and Jun 2026 are present.
- One legacy initial migration creating `core`, `ops`, `analytics`, and the derived
  `public.bank_metrics` table with public read-only RLS.
- CI quality checks on Linux and PowerShell regression/full checks on Windows.
- CI migration validation uses a pinned Supabase CLI against an ephemeral local database: it
  rebuilds all repository migrations, lints the result, and runs a read-only legacy-schema smoke
  check without remote credentials or project linking.
- Local bootstrap and both CI platforms use CPython 3.12.14 and `uv` 0.12.6; locked checks fail
  on dependency drift without rewriting `uv.lock`.
- Production migration deployment remains manual and is hardened on `main` with a real
  main-only gate, serialized execution, pinned tooling, local integrity/destructive-DDL checks,
  structured-JSON remote-history and dry-run gates, Vault-free pending-only push, and read-only
  post-push verification. It never repairs history, resets remote, or forces out-of-order
  migrations. The workflow has been used successfully for the verified PR10, PR11, PR13, PR14,
  PR15, PR15a, PR16, PR17, and PR18 deployments.
- The placeholder refresh schedule is disabled on `main`. The workflow remains available for manual
  database preflight; real `mbm refresh` is not implemented or enabled.
- PowerShell bootstrap, shared command, regression, and full-check scripts; the update flow is
  main-only, requires a clean tree tracking `origin/main`, rejects local/diverged history, and uses
  explicit fetch plus fast-forward.
- Streamlit dashboard in Spanish that reads only `public.regulatory_bank_metrics_v1`.
- PR21 `feat/cnbv-regulatory-slice` implements ADR 0012 without a database migration:
  - Curated YAML definitions for four banks, three CNBV concepts, three canonical mappings, and the
    second reporting scope `bank_with_sofom_er`. `cnbv_portfolio` is `active` at version 2.
  - `mbm publish-definitions` publishes that YAML as immutable versions in one transaction and
    fails closed on changed, missing, or older published heads.
  - `mbm ingest-cnbv-slice` stores the exact source files, catalogs the release, and persists the
    72 facts of the slice with full lineage. Clean first facts are accepted by policy. Revised
    values stay pending, and `mbm review-fact` records the human decision.
  - Integration tests run against a disposable local PostgreSQL named by
    `MBM_TEST_DATABASE_ADMIN_URL`; CI runs them on its ephemeral Supabase database.
  - A local run over the full retained snapshot stored 72 facts, accepted 72, and produced 36
    canonical observations. The repeated run ended as `no_change` with zero new facts.
- PR22 `feat/versioned-metric-engine-schema` implements ADR 0013 with one migration,
  `20261225210000_versioned_metric_engine_schema.sql`:
  - Six private tables in `metrics`: definitions, versions, declared inputs, calculation runs,
    observations, and observation inputs.
  - The database itself refuses mixed scopes, inputs outside the declared contract, incomplete
    inputs, false input hashes, and values outside the exact decimal domain.
- PR23 `feat/metric-loans-to-deposits` adds the first metric without a database migration:
  - `mbm publish-definitions` also publishes metric definitions. `loans_to_deposits` version 1 is
    `active`, and an active metric must name a registered Python implementation.
  - `mbm calculate-metrics` calculates it from the current publishable facts, rounds once with exact
    arithmetic, and stores each value with its two source facts in one audited run.
  - A missing or ambiguous input, or deposits that are not positive, produces no value. The run
    records the reason.
- PR24 `feat/quality-review-workflow` implements ADR 0014 with one migration,
  `20261225233000_quality_review_workflow.sql`:
  - `audit.quality_issues` and `audit.quality_issue_resolutions` are append-only. An accepted fact
    cannot have an open `BLOCKER` or `REVIEW` issue; the database checks this at commit.
  - Pending facts, stopped ingestion runs, and metric values that cannot be calculated create
    issues. A bank without any input for a month is now reported.
  - `mbm flag-fact`, `mbm list-issues`, and `mbm resolve-issue` complete the review workflow.
- PR25 `test/revisions-idempotency-point-in-time` completes the Phase 7 scenarios in
  `tests/test_phase7_scenarios.py` without changing product code. The database CI job now runs the
  whole suite and fails below 80% coverage.
- PR26 `feat/serving-query-layer` implements ADR 0015 with one migration,
  `20261226003000_serving_query_layer.sql`:
  - `mbm publish-metrics` makes `public.regulatory_bank_metrics_v1` equal to the current publishable
    metric values in one transaction. Anonymous readers can only read that table.
  - A revocation, a displacing acceptance, or a serious issue removes the affected public rows in its
    own transaction.
  - `serving.current_publishable_facts_v2` and `semantic.canonical_observations_v2` return the same
    rows as v1 without comparing every pair of facts. New readers use v2.
- PR27 `feat/dashboard-first-regulatory-slice` reads that table through the Supabase REST API with the
  publishable key only; it refuses secret keys. It shows one month by bank, one bank over time, the
  missing banks, and the scope, comparability, methodology, and source file of each value.
- PR28 `feat/cnbv-backfill-runner` implements ADR 0016: `mbm backfill` reads the CNBV package once
  and commits each month in its own audited run, resumes finished months, and quarantines incomplete
  ones. A local run loaded June 2025 to June 2026 from the real CNBV file.
- `fix/cnbv-source-changes` follows two CNBV changes that had stopped every real read: a new TLS
  intermediate (ADR 0010 amendment) and a new row layout (ADR 0011 amendment).
- PR29 `feat/cnbv-backfill-pilot-13-months` adds `mbm backfill-report` and the manual production workflow
  `Load CNBV history`. The local pilot was clean and agrees with the CNBV bulletin; the evidence is in
  `docs/qa/cnbv-backfill-pilot.md`.
- PR30 `feat/cnbv-historical-mappings-2025-2026` starts the three mappings on 1 January 2025. The evidence
  for each batch is in `docs/qa/cnbv-historical-mappings.md`. PR31
  `feat/cnbv-historical-mappings-2022-2024` moves the start of loans and deposits to 1 January 2022, and of
  net income to 1 January 2023, because banks could use two interest methods in 2022.
- PR32 `feat/market-share-metrics` implements ADR 0018 with one migration,
  `20261226120000_metric_input_addressing.sql`. A metric input can name a fixed institution and an earlier
  month. `loans_market_share` and `deposits_market_share` divide a bank by the published CNBV total of
  multiple banking, which the backfill now loads as a fifth entity (30 facts per month).
- PR33 `feat/growth-and-percentiles` implements ADR 0019. `loans_yoy_growth` and `deposits_yoy_growth` are
  stored metrics. The historical percentile of a bank is a pure function over the published rows, defined in
  `config/analytics.yml` and not stored.
- PR34 `feat/comparable-bank-rankings` implements ADR 0020: a monthly ranking of the covered banks, only with
  `EXACT` values of one scope and one definition version, with its coverage. It is not stored.
- PR35 `feat/banking-alerts-and-drivers` implements ADR 0021: three deterministic alerts (historical extreme,
  largest monthly change, missing value) and the split of a monthly change between the two inputs of the
  metric. They are pure functions over the published rows and are not stored or sent anywhere.
- PR36 `docs/multi-regulator-readiness-review` adds ADR 0022 and a test-only fictitious regulator. The database
  core, the metric engine, and publication accept a second regulator without a migration. Configuration,
  publication of definitions, ingestion, and the subject perimeter of the metrics remain tied to one system.
- `feat/all-banks-window` extends the reviewed definitions and `mbm backfill` from four banks to the 56 banks
  with figures since January 2022, each with its own first and last month (ADR 0016 amendment, evidence in
  `docs/qa/cnbv-all-banks.md`). It has no migration. Run `52049123996` of `Load CNBV history` loaded all of
  them in production (`docs/operations/all-banks-production-load.md`).
- `feat/bank-delinquency` adds stage 1 and 2 loans, stage 3 loans, and the metric `delinquency_ratio`, which equals
  CNBV's own IMOR (evidence in `docs/qa/cnbv-delinquency.md`). `mbm backfill` loads five concepts per bank instead of
  three. It has no migration and is loaded in production since run `52049123996`.
- `feat/minimum-amount` hides a ratio in the dashboard when the amount it divides by is below 250 million pesos
  (ADR 0023, `minimum_amounts` in `config/analytics.yml`). Stored and published values do not change. It also covers
  `return_on_assets` and `return_on_equity`, whose base is the average of twelve month-end balances
  (`base_divisor: 12`, definition version 2).
- `feat/bank-profitability` adds total assets, equity, and the metrics `return_on_assets` and `return_on_equity`, which
  equal CNBV's own ROA and ROE from January 2024 on (evidence in `docs/qa/cnbv-profitability.md`). `mbm backfill` loads
  seven concepts per bank. It has no migration and is loaded in production since run `52049123996`.
- `feat/banxico-reader` reads CETES 28 days, INPC, and UDI from Banxico to a CSV file
  (`docs/operations/banxico-reader.md`). It was checked locally with a real response of
  27 December 2026; the reader itself stores nothing.
- `feat/banxico-card-comparison` (branch `feat/banxico-card-comparison`) reads Banxico credit card comparison PDFs
  (`docs/qa/banxico-cards.md`); nothing is stored or published.
- `feat/monthly-update` prepares a manual workflow that finds the last 13 closed CNBV months and loads them
  (`docs/operations/monthly-update.md`). It has no schedule: the owner has not activated a monthly update.
- `feat/bank-capital-reader` reads the monthly ICAP table of the banks from CNBV PDFs and bulletins and checks one
  against the other (`docs/qa/cnbv-bank-capital.md`). The reader only writes a CSV.
- `feat/sofipo-readers` reads the SOFIPO history and the monthly NICAP from CNBV files and checks every company and
  month (`docs/qa/cnbv-sofipo.md`). The reader only writes CSV files.
- `feat/official-indicators` adds `reported.official_indicator_values` and
  `public.official_indicators_v1` (ADR 0024, `docs/operations/official-indicators.md`).
  `mbm load-official-indicators` stores the verified bank capital, SOFIPO, and Banxico indicators
  with revisions, and `mbm publish-official-indicators` copies the latest revisions to the public
  table for anonymous read-only access. Its migration `20261227010000_official_indicators.sql` is deployed and
  the bank capital, SOFIPO, and Banxico indicators are loaded (see "Production data").
- `feat/official-indicators-dashboard` adds the bank capital, SOFIPO, and CETES/inflation/UDI
  views to the local dashboard only; nothing is published.
- The Banxico reader and official-indicator loader were checked locally with a real Banxico
  response of 27 December 2026 before the production load.
- `perf/dashboard-loading` keeps every displayed value, text, and order of the “Indicadores de
  bancos” screen unchanged while loading light rows without `inputs`; it loads each metric's
  light inputs only when needed (active-alert metrics at load and the selected metric on demand)
  tied to the loaded row count and newest `published_at`, fetches alert driver rows in one paged
  request per metric (reused by the selected detail row when present), confirms exact count and
  newest `published_at` around parallel paged reads, and caches the immutable dataset with
  `st.cache_resource`. Synthetic 18,000-row profiling removed repeated full scans and per-row
  decimal contexts from dashboard processing.
- `feat/undo-load` adds `mbm undo-load` and the manual `Undo CNBV load` workflow to undo one CNBV
  load by appending human `REVOKE` decisions in batches, dry run by default
  (`docs/operations/undo-load.md`). No database migration. Not run in production.
- `feat/saver-alerts-engine` adds a pure saver alert engine and `mbm backtest-saver-alerts`
  (NICAP category drop, ICAP threshold crossing, unusual IMOR rise, SOFIPO missing data, monthly
  summary). All rules in `config/saver_alerts.yml` are `draft` and run only in backtest mode until
  the owner approves ADR 0025 (Proposed). No emails, storage, accounts, or database migration
  (`docs/operations/saver-alerts.md`).
- `perf/publish-once` makes `mbm publish-metrics` read the publishable view once into a temporary
  table and compare column by column. Same content and transaction; no database migration.
- `feat/automatic-savings-rates` adds `config/savings_rates.yml`, pure savings-rate rules, a
  polite two-reading reader with saved-copy mode, `mbm read-savings-rates`,
  `mbm savings-rates-context` (prints current fingerprints and skeleton text for review without
  writing YAML), and the daily `Read savings rates` workflow (ADR 0026 Proposed,
  `docs/operations/savings-rates.md`). The evidence model combines literal bounded passages
  (no arbitrary `.{0,N}` gaps), optional separate GAT pattern, required bounded passages,
  one-link document discovery, hidden/struck HTML exclusion, and strict challenge detection;
  conditions must be lasting and amounts/conditions/numbers are literal-checked. A fail-closed
  structural guard requires `context_fingerprints` for every evidence passage of every readable
  product (pattern, gat_pattern, each requires, cross_check, valid_until): the SHA-256 of the
  skeleton (normalized, casefold, numbers with separators and adjacent month names normalized,
  collapsed spaces) of the 300-character skeleton window around every match, cut at
  `guard_until` and word boundaries; a missing or different fingerprint hides with
  `context_changed`, while changed numbers/dates of the same shape still go through the other
  rules. The word guard remains the second layer with the 300-character `warning_text` window,
  added stems and phrases (`agotad-`, `caducad-`, `retirad-`, `fuera de vigencia`, `deja de`,
  `nuevo ingreso`, `por primera vez`, `próximamente`, `fin de <mes>`, `solo por hoy`,
  `hasta agotar`, `N primeros meses`) and ranges `del <date> al <date>` without `vigente`;
  `expected_warnings` cannot skip `context_changed`, and `guard_until` bounds both windows.
  State schema v3 stores quotes, withdrawal, and `needs_confirmation`; an unreadable previous
  state keeps values pending until a later Mexico City day confirms, and an unreadable state
  with the site down stores `needs_confirmation` so the first value read later is held until
  another day. `rates.json` follows the exact site contract with no `gat_real`, and the
  workflow reads the last successful `main` run. Fingerprints were filled from the saved
  copies; the offline run publishes 21 of 47 products and hides 26, all `link_only` (the four
  Stori and two DiDi products whose legal text sits in hidden blocks now stay `link_only`
  without patterns; no visible passage exists to fingerprint). No database migration and
  no production publication; the rules cannot detect an institution publishing a
  wrong rate consistently, a no-GAT rate and cross-check changed together, or an isolated
  GAT-real change inside the 2%-8% inflation sanity range (GAT real is never written to
  `rates.json`), and a harmless rewording near a rate hides it until fingerprint review.
- `feat/savings-rates-first-batch` makes four more products readable (two DiDi Cuenta, `Klar Max`,
  `Ahorro Hey`) and reviews the two Plata products whose page text changed. Configuration, tests,
  and docs only: no rule, schema, or database change. A live read from a home connection on
  2026-12-29 published 25 of 47 and kept 22 `link_only`; GitHub runners get fewer because
  Kapital's robots check fails there. Revolut stays `link_only`: its withdrawal wording is on a
  separate official page, which the current evidence rules do not accept.
- ADR 0028 (Proposed) adds the nine Openbank, BBVA, and Kubo products: declared document
  domains (`official_asset_domains`), documents named by an official page's script
  (`script_document`), `N mil` amounts, and the wording `3 meses`/`1 año` for 90/365 days. A live
  read from a home connection on 2026-12-29 published 34 of 47. GitHub runners have not been
  tried against these three sites. No database migration.
- `feat/public-data-branch` adds the public data publication path for the static site
  (ADR 0027 Proposed, `docs/operations/public-data.md`): `mbm export-public-banxico`,
  `mbm export-public-rates` (removes `cita`), `mbm check-public-data` as the last gate, the
  daily `Read savings rates` workflow exporting `tasas.json`, the new daily
  `Read Banxico indicators` workflow using `BANXICO_API_KEY` only in the presence-check and
  `read-banxico --save-response` steps, and one shared `scripts/publish_public_data.sh` that
  publishes only `tasas.json` and `banxico.json` plus a README to the orphan `datos` branch
  without force. No database or migration.
- `feat/public-bank-health` adds the public `salud.json` path with no production access or keys
  (`docs/operations/bank-health.md`): file download, export, gate, and the weekly `Read bank health`
  workflow on a throwaway local database. Its schedule is off unless the repository variable
  `AUTO_HEALTH` is `on`. Accepted corrections go to `cambios-salud.json` in the same commit.
- `feat/banxico-cards-public` adds `mbm download-banxico-cards`, `mbm export-public-cards`, and
  `mbm check-public-data --kind tarjetas`, publishing `tarjetas.json` and the newest 500
  same-month corrections in `cambios-tarjetas.json` (`docs/operations/banxico-cards-public.md`).
  The weekly cards workflow is off until repository variable `AUTO_CARDS` equals `on`; no database or migration.
- `feat/daily-savings-rates` runs `Read savings rates` every day at 14:17 UTC and keeps one
  GitHub issue for products that were published and then hidden. `mbm report-savings-rate-drops`
  writes the Markdown list, `drops.json` keeps an unchanged drop until the product publishes
  again, and `robots_disallowed` now records the HTTP status or error class of `robots.txt`.
  Rate rules, `rates.json`/`tasas.json`, and the other workflows are unchanged. No database
  migration.
- `feat/laptop-savings-rates` makes the owner's computer the main savings-rate reader
  (`scripts/local_savings_rates.sh`, Windows task `MBM tasas diarias`). The daily workflow is
  now a backup that runs only after five days without a laptop publication and then opens one
  `laptop-stale` issue. No rule, public format, or database change.
- Production has real facts, calculated metrics, and the public v1 dataset. See "Production data".

## Architecture status

`Regulatory Data Core v1: APPROVED / IMPLEMENTATION STARTED — PR10 AND PR11 DEPLOYED /
VERIFIED; PR12 MERGED / COMPLETE; PR12 PRODUCTION STORAGE PROVISIONED / VERIFIED; PR13
MERGED / COMPLETE; PR13 PRODUCTION DEPLOYMENT COMPLETE / VERIFIED; PR14 MERGED /
COMPLETE; PR14 PRODUCTION DEPLOYMENT COMPLETE / VERIFIED; PR15 MERGED / COMPLETE;
PR15 PRODUCTION DEPLOYMENT COMPLETE / VERIFIED; PR15A MERGED / COMPLETE;
PR15A PRODUCTION DEPLOYMENT COMPLETE / VERIFIED; PR16 MERGED / COMPLETE;
PR16 PRODUCTION DEPLOYMENT COMPLETE / VERIFIED; PR17 MERGED / COMPLETE;
PR17 PRODUCTION DEPLOYMENT COMPLETE / VERIFIED; PR18 MERGED / COMPLETE;
PR18 PRODUCTION DEPLOYMENT COMPLETE / VERIFIED; PR19 MERGED / COMPLETE;
PR19 NO PRODUCTION DEPLOYMENT REQUIRED; PR19 NO DATABASE MIGRATION;
PR20 MERGED / COMPLETE; PR20 NO DATABASE MIGRATION;
PR21 MERGED / NOT RUN IN PRODUCTION; PR22 MERGED / DEPLOYED;
PR23 MERGED / RUN IN PRODUCTION; PR23 NO DATABASE MIGRATION;
PR24 MERGED / DEPLOYED; PR25 MERGED / NO DATABASE MIGRATION;
PR26 MERGED / DEPLOYED; PR27 MERGED / NO DATABASE MIGRATION;
PR28 MERGED / NO DATABASE MIGRATION; PR29 MERGED / NO DATABASE MIGRATION;
PR30 MERGED / NO DATABASE MIGRATION; PR31 MERGED / NO DATABASE MIGRATION;
PR32 MERGED / DEPLOYED; PR33 MERGED / NO DATABASE MIGRATION;
PR34 MERGED / NO DATABASE MIGRATION;
PR35 MERGED / NO DATABASE MIGRATION;
PR36 MERGED / NO DATABASE MIGRATION`

Architecture ADRs 0003–0007 are accepted and frozen on `main`. They establish separate institution
and registration identity, temporal/review and supersession semantics, controlled reporting scope,
and Git/YAML editorial authority with Python as executable authority. ADR 0008 is Accepted
and frozen on `main`. ADR 0009 is Accepted.
ADR 0007 remains unchanged. Semantic effectiveness rules remain those frozen in ADR 0008.
ADR 0010 is Accepted and frozen on `main`.
ADRs 0003–0009 remain unchanged. ADR 0010 remains unchanged.
ADR 0011 is Accepted and frozen on `main`. ADR 0012 is Accepted. ADR 0013 is
Accepted. ADR 0014 is Accepted. ADR 0011 is the durable PR20
parsing contract. This summary does not replace it.

- PR20 is MERGED / COMPLETE through GitHub PR #34 at
  `e22c4a1bc8e810fc57dfd54e7bee6b5aeb74a3a6`. Phase 1 is complete: it implements
  the bounded raw-DEFLATE member stream locally, including the authoritative runtime
  decompressed-byte counter and the 1 GiB cap. Phase 2 is complete, including its
  corrective commit and independent review: bounded physical-line reading, strict
  historical row syntax, `SourcePeriod`, `SourceNumber`, and `HistoricalSeriesRow`.
  Provisional ZIP-level row delivery is internal to the historical parser and is not a
  public artifact API. Phase 3 is complete, including its independent review: strict
  concept-catalog and institution-catalog parsing, exact catalog indexes, and full
  historical referential closure. Phase 4 is complete, including its full-member
  source-period range correction and independent review: a generic exact-code source
  selector, the reviewed three-period source selection, five-field identity enforcement
  over retained rows, and the exact 72-row slice result whose `source_period_min` and
  `source_period_max` span every row of the historical member, built in one historical
  pass. Phase 4 selector tests use synthetic offline data. Phase 5 is complete,
  including independent review: the production parser passed against the
  full retained observed snapshot, and a tiny real-derived parser-compatibility fixture
  is committed. That fixture is not publication evidence, and the full historical ZIP,
  the decompressed historical CSV, and the full catalogs are not stored in the
  repository. The local integration proof is recorded in
  `docs/context/pr20-phase5-local-integration.md`. The final complete PR20
  implementation review is complete. Its corrections cover data-descriptor and header
  drift classification, the frozen historical member name, and the reported line of
  invalid catalog UTF-8, with added contract tests. After those corrections the parser
  was run again on the full retained snapshot and reproduced the committed fixture byte
  for byte.
- The PR20 source spike reviewed the same snapshot as PR19 (release identity unchanged). The
  historical member has 13,964,445 data rows.
- Source row identity is the five-field key `(sector, idconcepto, entidad, periodo.raw, saldo)`.
  The four-field key without `saldo` is not unique. No row is deduplicated, and no winner is
  chosen.
- PR20 preserves `saldo` codes `130` and `133` as an opaque source dimension and asserts no
  reporting scope. ADR 0012 resolves them for persistence: `130` is `individual_legal_entity` and
  `133` is `bank_with_sofom_er`.
- The reviewed vertical slice has 36 target combinations: 4 institutions × 3 concepts × 3
  periods. Each combination has both `saldo` codes, so the slice is 72 raw rows.
- `PR20_FULL_ZIP_STREAM_CAP_DESIGN_RESOLVED`: the design is a raw-DEFLATE member stream with an
  authoritative runtime decompressed-byte counter and a 1 GiB (1,073,741,824-byte) cap.
- ADR 0012 also resolves source units (`MXN`, no scaling) and `period_end` (last day of the month).

## Legacy status

- Schemas `core`, `ops`, and `analytics` are legacy and frozen for the v1 transition.
- `public.bank_metrics` is an existing legacy derived surface.
- The legacy initial migration remains immutable.
- The repository contains exactly fifteen migrations. They define the seven v1 responsibility
  schemas, the three deployed PR10 registry primitives, the five deployed PR11 evidence catalog
  relations, the deployed PR13 audit ingestion lifecycle, the deployed PR14 institution
  identity/taxonomy schema, the deployed PR15 reported-fact schema, the deployed PR15a
  review-decision schema, and the deployed PR16 fact current/as-of query surfaces,
  and the deployed PR17 semantic mapping schema, and the deployed PR18 canonical observation
  view, the deployed PR22 metric engine schema, the deployed PR24 quality schema, the deployed PR26 serving layer, the deployed PR32 metric input addressing, and the deployed official indicators migration. Production has exactly fifteen migrations.
  Production contains `semantic.canonical_observations_v1`. Production contains the five empty
  PR17 semantic tables. There is no dual-write.
- `public.regulatory_bank_metrics_v1` exists in production since PR26 and holds the 18,413 rows of all banks.

## Operational state

- Development uses two laptops with independent Git clones outside OneDrive or other sync folders.
- GitHub synchronizes code, branches, and migrations.
- Both laptops and GitHub jobs may use one shared remote Supabase backend.
- The mandatory read-only remote inventory is complete. The remote was classified as pristine
  before bootstrap.
- Production migration history is exactly:
  - `202608250001 / initial_schema`
  - `20260827223312 / data_core_schema_primitives`
  - `20260828164124 / evidence_catalog_schema`
  - `20260830234552 / ingestion_run_lifecycle`
  - `20260916202900 / institution_identity_schema`
  - `20260919143000 / reported_fact_schema`
  - `20260919180000 / review_decision_events`
  - `20260922120000 / fact_current_as_of_queries`
  - `20260926093000 / semantic_mapping_schema`
  - `20261002140000 / canonical_observation_view`
  - `20261225210000 / versioned_metric_engine_schema`
  - `20261225233000 / quality_review_workflow`
  - `20261226003000 / serving_query_layer`
  - `20261226120000 / metric_input_addressing`
  - `20261227010000 / official_indicators`
- This repository snapshot contains exactly fifteen migrations and production has exactly fifteen
  migrations. Pending production migrations: none.
  Production contains `semantic.canonical_observations_v1`. Production data remained
  unchanged from PR18 to PR19: zero real CNBV artifacts, zero evidence rows, zero reported facts,
  zero review decisions, and zero canonical observations. PR19 required no database
  migration and no production deployment, and it performed no DB, Supabase, or
  ArtifactStore write.
- The legacy objects remain intact and frozen, and all 10 legacy tables remain empty.
- `mbm doctor --database` passes against the legacy baseline. The last completed production
  migration dry-run, after the PR18 deployment, was a no-op.
- The remote contains the seven v1 responsibility schemas: `evidence`, `registry`, `reported`,
  `semantic`, `metrics`, `audit`, and `serving`.
- The remote contains `registry.measurement_units`, `registry.reporting_scopes`, and
  `registry.reporting_scope_versions`; all three tables are empty. Production `registry` has
  exactly ten ordinary tables. `btree_gist` is installed in schema `extensions`.
- Production contains exactly five PR11 evidence catalog tables: `evidence.regulators`,
  `evidence.sources`, `evidence.source_definition_versions`, `evidence.source_releases`, and
  `evidence.source_artifacts`; all five tables are empty.
- PR12 production Storage provisioning workflow run `33358758863` completed successfully and was
  executed exactly once. Production has exactly one private `regulatory-artifacts` bucket, it
  contains zero objects, and no applicable public, `anon`, or `authenticated` Storage policy
  exposes it. No MIME-type restriction is configured.
- The repository intentionally has no explicit per-bucket file-size override. Production reports
  an effective/default `file_size_limit` of 52,428,800 bytes (50 MiB); this is accepted as the
  current platform/default/effective Storage capacity, not a repository-selected per-bucket
  restriction. No repair or second provisioning run was performed.
- PR12 made no SQL migration. PR13 production database deployment workflow run `35168042980`
  completed successfully and was executed exactly once. Production contains
  `audit.ingestion_runs` and `audit.ingestion_run_artifacts`; both tables are empty. RLS is
  enabled with no policies, `service_role` retains only the intended narrow privileges, and no
  SECURITY DEFINER functions were introduced.
- PR14 production database deployment workflow run `35235936358` completed successfully and was
  executed exactly once. Production contains `registry.institutions`,
  `registry.institution_definition_versions`, `registry.regulatory_registrations`,
  `registry.institution_aliases`, `registry.institution_cohorts`,
  `registry.regulatory_concepts`, and `registry.regulatory_concept_scopes`; all seven PR14
  tables exist and are empty. RLS is enabled on all seven with zero policies, `service_role`
  is SELECT-only, `public` / `anon` / `authenticated` have no table access, and no PR14
  SECURITY DEFINER functions exist. PR10, PR11, PR12, PR13, and legacy objects remain intact.
- PR15 production database deployment workflow run `35453698235` completed successfully and was
  executed exactly once. It applied only `20260919143000_reported_fact_schema.sql`. Production
  migration history is aligned at six, post-push pending is none, and the final dry-run was a
  no-op. Independent read-only verification confirmed `reported.reported_facts` exists with
  exactly 28 columns and zero rows. RLS is enabled with zero policies. `service_role` has SELECT
  and narrow column-level INSERT only, with no UPDATE or DELETE. The two PR15 functions are not
  SECURITY DEFINER. The predecessor column is not unique, so multiple observed successors remain
  possible. PR10–PR14 and legacy objects remain intact and empty.
- GitHub PR #24 merged PR15a at `b3a83c0f92ad5d22948e3453d62988e9c26ee2cc`. PR15a production
  database deployment workflow run `35467183915` completed successfully and was executed exactly
  once. It applied only `20260919180000_review_decision_events.sql`. Production migration
  history is aligned at seven, pending migrations are none, and the final production dry-run
  was a no-op. Independent secret-safe read-only verification confirmed production contains
  `audit.review_decisions`, `audit.effective_review_decisions`, and
  `audit.effective_review_decisions_as_of(timestamptz)`. `audit.review_decisions` exists with
  exactly 11 columns and zero rows. RLS is enabled with zero policies. The table is append-only
  with a strict per-fact timeline, decision vocabulary `ACCEPT` / `REJECT` / `REVOKE`, actor
  vocabulary `HUMAN` / `SYSTEM_POLICY`, same-fact correction lineage, and no unique
  correction-target constraint. `service_role` has SELECT and narrow column-level INSERT only,
  with no UPDATE, DELETE, or INSERT on `review_decision_id`. No PR15a SECURITY DEFINER
  functions exist. All PR10–PR15a runtime tables remain empty. Legacy objects remain intact
  and empty. `audit.quality_issues` remains absent.
- GitHub PR #26 merged PR16 at `77da4a2fe0f507fe061db03090637bd50b72d037`. Post-merge main CI
  run `35871818779` succeeded. Read-only production preflight run `35872608536` succeeded
  exactly once for this SHA and ran `mbm doctor --database`; real `mbm refresh` remained
  disabled. PR16 production database deployment workflow run `35874772998` completed
  successfully and was executed exactly once. It applied only
  `20260922120000_fact_current_as_of_queries.sql`. Production migration history is aligned at
  eight, pending migrations are none, and the final production dry-run was a no-op.
  Independent read-only production verification is complete. Production contains the five PR16
  objects `serving.reported_fact_revision_ancestry`, `serving.current_observed_facts`,
  `serving.current_publishable_facts`, `serving.observed_facts_as_of(timestamptz)`, and
  `serving.publishable_facts_as_of(timestamptz)`. Reported facts, review decisions, current
  observed rows, current publishable rows, and zero
  as-of query results. Prior PR10–PR15a
  runtime tables remain empty. Legacy objects remain intact and empty. No real CNBV facts
  exist. `metrics.metric_definitions` and `metrics.metric_observations` remain absent. Production
  `metrics` remains an empty responsibility shell. The absences in this entry describe the PR16 date.
  Metrics implementation remains absent in production. `public.regulatory_bank_metrics_v1` remains absent. `audit.quality_issues` remains
  absent.
- GitHub PR #28 merged PR17 at `e060a605b43132fd306b718ac05c5309140a23b1`. Post-merge main CI
  run `36668137372` succeeded. PR17 production database deployment workflow run `36669660851`
  completed successfully and was executed exactly once. It applied only
  `20260926093000_semantic_mapping_schema.sql`. Production migration history is aligned at
  nine, pending migrations are none, and the final production dry-run was a no-op.
  Independent read-only production verification is complete and classified
  `PR17_PRODUCTION_VERIFICATION_PASS`. Production contains the five PR17 tables
  `semantic.canonical_concepts`, `semantic.canonical_concept_versions`,
  `semantic.canonical_concept_version_scopes`, `semantic.concept_mappings`, and
  `semantic.concept_mapping_versions`. All five tables exist and are empty.
  RLS is enabled on all five with zero policies. `service_role` is SELECT-only, with no
  INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, or TRIGGER. `anon`, `authenticated`, and
  `PUBLIC` have no table access. No column-level grants exist. No canonical definitions are
  seeded and no mappings are seeded. Overlapping mapping validity remains allowed, and
  there is no exclusion constraint. Prior PR10–PR16 runtime tables remain empty. Legacy objects
  remain intact and empty. No real CNBV facts exist.
  Semantic effectiveness rules remain those frozen in ADR 0008.
- GitHub PR #30 merged PR18 at `e8515dc89e994dc2766504bfebe18ef0487eb939`. Post-merge main CI
  run `37156145354` succeeded. PR18 production database deployment workflow run `37165967164`
  completed successfully and was executed exactly once. It applied only
  `20261002140000_canonical_observation_view.sql`. Production migration history is aligned at
  ten, pending migrations are none, and the final production dry-run was a no-op.
  Independent read-only production verification is complete and classified
  `PR18_PRODUCTION_VERIFICATION_PASS`. Production contains
  `semantic.canonical_observations_v1`, an ordinary view with `relkind` `v`,
  `security_invoker=true`, exactly 21 columns, unconstrained `numeric` `canonical_value`
  (`atttypmod=-1`), and zero rows. `service_role` has SELECT only. `PUBLIC`, `anon`, and
  `authenticated` have no privileges. No column-level grants exist. Production semantic
  inventory is five ordinary tables, one ordinary view, zero materialized views, 11
  constraint-backed indexes, zero standalone PR18 indexes, zero routines, zero policies, and
  zero user triggers attributable to PR18. All five semantic tables remain empty.
  `reported.reported_facts`, `audit.review_decisions`, `serving.current_observed_facts`, and
  `serving.current_publishable_facts` remain at zero rows. Direct view dependencies are
  `serving.current_publishable_facts`, `registry.regulatory_registrations`,
  `registry.regulatory_concepts`, `semantic.concept_mappings`,
  `semantic.concept_mapping_versions`, `semantic.canonical_concept_versions`,
  `semantic.canonical_concept_version_scopes`, and `semantic.canonical_concepts`. The view
  does not depend directly on `reported.reported_facts`, `audit.review_decisions`,
  `audit.effective_review_decisions`, `serving.current_observed_facts`, or
  `serving.reported_fact_revision_ancestry`. Prior PR14–PR17 objects and legacy schemas
  remain present.
- GitHub PR #32 merged PR19 at `e5d828abc3ad7204f6c5198aa4b6f258795ed4ca`. Post-merge main
  CI run `37190054915` passed. PR19 required no database migration and no production
  deployment. Repository migrations: 15. Production migrations: 15.
  Pending production migrations: none. PR19 left production data unchanged.
- GitHub PR #36 merged PR22 at `4fe5b181f5fff4fd710ed546d9fc43e6611d0456`. The production project was
  paused by the free plan, so deployment runs `51857601467` and `51860828803` failed before any
  change. Run `51861397947` applied only `20261225210000_versioned_metric_engine_schema.sql`; its
  history check found no pending migration and its final dry-run was a no-op. No separate read-only
  inventory was made. The free plan pauses the project again after about a week without activity.
- The Vault-free production deployment hotfix is complete on `main`.
- PR10 v1 responsibility schemas, measurement units, and reporting scopes are merged, deployed,
  and verified in production.
- PR11 evidence catalog schema is merged, deployed, and verified in production.
- PR13 audit ingestion lifecycle is merged, deployed, and verified in production.
- PR14 institution identity and regulatory taxonomy schema is merged, deployed, and verified
  in production.
- PR15 reported-fact schema is merged, deployed, and independently verified in production.
- PR15a review-decision schema is merged, deployed, and independently verified in production.
- PR16 fact current and as-of queries are merged, deployed, and independently verified in
  production.
- PR17 semantic mapping schema is merged, deployed, and independently verified in production.
- PR18 canonical observation view is merged, deployed, and independently verified in production.
- PR19 CNBV release discovery is MERGED / COMPLETE. NO PRODUCTION DEPLOYMENT REQUIRED.
  NO DATABASE MIGRATION.
- Each laptop keeps its own untracked `.env` and local `.venv`.
- Secrets live outside the repository; no secret values belong in this snapshot.
- The canonical rules are in `docs/operations/operational-contract.md`.

## Roadmap progress

- `PR1 chore/freeze-operational-contract` — MERGED / COMPLETE.
- `PR2 chore/pin-python-uv-toolchain` — MERGED / COMPLETE.
- `PR3 fix/harden-two-laptop-update` — MERGED / COMPLETE.
- `PR4 fix/harden-database-preflight` — MERGED / COMPLETE.
- `PR5 ci/validate-supabase-migrations` — MERGED / COMPLETE; ephemeral migration CI exists and
  passes on `main`.
- `PR6 ci/harden-production-migration-deploy` — MERGED / COMPLETE; the hardened production
  deployment workflow was used successfully for PR10.
- `PR7 chore/disable-placeholder-refresh-schedule` — MERGED / COMPLETE; the placeholder schedule is
  disabled while real `mbm refresh` remains unavailable.
- `PR8 docs/regulatory-core-architecture-v1` — MERGED / COMPLETE; architecture ADRs are frozen on
  `main`.
- `PR9 refactor/versioned-config-contracts` — MERGED / COMPLETE; typed editorial configuration
  contracts and semantic bundle validation are on `main`.
- `PR10 feat/data-core-schema-primitives` — MERGED / COMPLETE; production deployment is COMPLETE /
  VERIFIED.
- `PR11 feat/evidence-catalog-schema` — MERGED / COMPLETE; production deployment is COMPLETE /
  VERIFIED.
- `PR12 feat/artifact-storage-contract` — MERGED / COMPLETE; production Storage is PROVISIONED /
  VERIFIED.
- `PR13 feat/ingestion-run-lifecycle` — MERGED / COMPLETE; production deployment is COMPLETE /
  VERIFIED.
- `PR14 feat/institution-identity-schema` — MERGED / COMPLETE; production deployment is COMPLETE /
  VERIFIED.
- `PR15 feat/reported-fact-schema` — MERGED / COMPLETE; production deployment is COMPLETE /
  VERIFIED.
- `PR15a feat/review-decision-events` — MERGED / COMPLETE; production deployment is COMPLETE /
  VERIFIED.
- `PR16 feat/fact-current-as-of-queries` — MERGED / COMPLETE; production deployment is COMPLETE /
  VERIFIED.
- `PR17 feat/semantic-mapping-schema` — MERGED / COMPLETE; production deployment is COMPLETE /
  VERIFIED.
- `PR18 feat/canonical-observation-view` — MERGED / COMPLETE; production deployment is COMPLETE /
  VERIFIED.
- `PR19 feat/cnbv-release-discovery` — MERGED / COMPLETE. NO PRODUCTION DEPLOYMENT REQUIRED.
  NO DATABASE MIGRATION.
- `PR20 feat/cnbv-three-period-parser` — MERGED / COMPLETE. NO PRODUCTION DEPLOYMENT REQUIRED.
  NO DATABASE MIGRATION.
- `PR21 feat/cnbv-regulatory-slice` — MERGED / NOT RUN IN PRODUCTION. NO DATABASE MIGRATION.
  Its one-off command `ingest-cnbv-slice` did not run there; the load reuses its code through `mbm backfill`.
  GitHub PR #35 merged it at `c48d9f88a998c7c77321bba11b15b6e54bfb2c49`.
- `PR22 feat/versioned-metric-engine-schema` — MERGED / DEPLOYED. ONE DATABASE MIGRATION.
- `PR23 feat/metric-loans-to-deposits` — MERGED / RUN IN PRODUCTION. NO DATABASE
  MIGRATION. GitHub PR #37 merged it at `cdaa52506c841270476e66512f3631c42f40cd4f`.
- `PR24 feat/quality-review-workflow` — MERGED / DEPLOYED. ONE DATABASE MIGRATION. GitHub
  PR #38 merged it at `1671c5cc1e3ad6f4e0401c291c67d61c434baa57`; deployment run `51868674199`
  verified an aligned history and a no-op dry-run.
- `PR25 test/revisions-idempotency-point-in-time` — MERGED / COMPLETE. NO DATABASE MIGRATION. GitHub
  PR #39 merged it at `43e26648671b32ec9fc3324c141cbebd4a49a8c8`.
- `PR26 feat/serving-query-layer` — MERGED / DEPLOYED. ONE DATABASE MIGRATION. GitHub PR #40
  merged it at `6da62481b623b516dfc695f9422a48f26970cef8`; deployment run `51874223412` verified an
  aligned history and a no-op dry-run.
- `PR27 feat/dashboard-first-regulatory-slice` — MERGED / COMPLETE. NO DATABASE MIGRATION. GitHub
  PR #41 merged it at `894efcf646f12f5ebd304042e568adab3a6dc6d7`.
- `PR28 feat/cnbv-backfill-runner` — MERGED / COMPLETE. NO DATABASE MIGRATION. GitHub PR #42 merged
  it at `465455349c032ee6034a12752af2d2fd8ba95a2c`.
- `PR29 feat/cnbv-backfill-pilot-13-months` — MERGED / COMPLETE. NO DATABASE MIGRATION. GitHub PR #45 merged
  it at `592266409b1c30f2a0668cfb74b692afbe4272e1`. The first production
  load covered the whole history, so the 13-month pilot did not run there.
- `PR30 feat/cnbv-historical-mappings-2025-2026` — MERGED / COMPLETE. NO DATABASE MIGRATION.
- `PR31 feat/cnbv-historical-mappings-2022-2024` — MERGED / COMPLETE. NO DATABASE MIGRATION. GitHub
  PR #47 merged it at `e5ff5d78b2c1692e4155a15296e80b66c7980bbb`.
- `PR32 feat/market-share-metrics` — MERGED / DEPLOYED. ONE DATABASE MIGRATION. GitHub PR #48 merged it at
  `44c3ee6b853de8ee2e4993bdea08ffa5008d8d82`; deployment run `51897323744` verified an aligned history and a
  no-op dry-run.
- `PR33 feat/growth-and-percentiles` — MERGED / COMPLETE. NO DATABASE MIGRATION. GitHub PR #49 merged it at
  `57bbe420c8f0dae59a7f2e7f1e340fc63be0a9b3`.
- `PR34 feat/comparable-bank-rankings` — MERGED / COMPLETE. NO DATABASE MIGRATION. GitHub PR #50 merged it at
  `65fa1fb08e0a23aec25309ddca6f96d63565756a`.
- `PR35 feat/banking-alerts-and-drivers` — MERGED / COMPLETE. NO DATABASE MIGRATION. GitHub PR #51 merged it at
  `2fae4a32e16d61d6a0d85ee13c12bce6dcbbe644`.
- `PR36 docs/multi-regulator-readiness-review` — MERGED / COMPLETE. NO DATABASE MIGRATION. GitHub PR #52 merged
  it at `0ec3a53f27a76dc2c3ab3964f438bda1f3b9b549`.
- Regulatory Data Core v1 schema work — STARTED / PR10 AND PR11 DEPLOYED / VERIFIED; PR12 MERGED /
  COMPLETE with production Storage PROVISIONED / VERIFIED; PR13 MERGED / COMPLETE with production
  deployment COMPLETE / VERIFIED; PR14 MERGED / COMPLETE with production deployment COMPLETE /
  VERIFIED; PR15 MERGED / COMPLETE with production deployment COMPLETE / VERIFIED; PR15a
  MERGED / COMPLETE with production deployment COMPLETE / VERIFIED; PR16 MERGED / COMPLETE with
  production deployment COMPLETE / VERIFIED; PR17 MERGED / COMPLETE with production deployment
  COMPLETE / VERIFIED; PR18 MERGED / COMPLETE with production deployment COMPLETE /
  VERIFIED; PR19 MERGED / COMPLETE with no production deployment required and no database
  migration.

## Known pending gates

- PR15 `feat/reported-fact-schema` is fully merged, deployed, and independently verified. PR15a
  `feat/review-decision-events` is MERGED / COMPLETE; production deployment is COMPLETE /
  VERIFIED. No `review_decisions` rows existed when it was deployed.
- Before the first at-least-once writer of review decisions exists, that writer PR must either
  guarantee exactly-once transactional decision insertion or add a client-supplied
  request/idempotency key with a `UNIQUE` contract. PR15a intentionally adds no such column and
  does not treat duplicate review events as harmless. PR21
  discharges this gate: a policy decision commits in the same transaction as its new fact, and a
  human decision must name the decision it extends.
- Sibling successor arbitration is enforced by the deployed PR16 fail-closed accepted frontier.
  Competing effective `ACCEPT` frontier members publish zero rows for that lineage. PR16 does
  not select a winner by timestamp or identifier and does not fall back to an accepted common
  ancestor.
- Quality issues and their review workflow are defined by ADR 0014. A revised fact is never accepted
  automatically.
- PR21 definitions-publishing gate: discharged. The first production load published 24 definitions.
- The `period_end` convention, registration-period behavior, dimensional behavior, and source units
  are decided in ADR 0012. PR19 does not discharge these semantic gates.
- PR21 `saldo` gate: discharged by ADR 0012. That the historical series uses the CNBV R12
  `cve_tipo_saldo` catalog remains an approved inference, not a CNBV statement about the series.
- PR22 and PR23 metric layers must fail closed on unresolved economic-key collisions.
- PR25 proves past cutoffs for reported facts. Rebuilding canonical observations or metrics at a past
  cutoff is not implemented.
- Current production effective/default Storage capacity remains 52,428,800 bytes (50 MiB).
  The observed historical ZIP is 68,899,653 bytes. The difference is 16,470,853 bytes over
  the current limit, so current capacity is insufficient for that observed ZIP. The bucket
  remains valid for objects within its effective limit.
  PR19 makes no ArtifactStore calls.
  Before PR21 performs the first real CNBV ArtifactStore/Supabase upload, a separately
  reviewed Storage capacity and/or upload-transport solution must be completed and verified.
  ADR 0017 is that reviewed solution: `SupabaseArtifactStore` stores a file of more than 40 MiB as verified
  parts plus a manifest. The first production load used it.
- PR21 package-consistency gate: ADR 0012 defines package consistency and publication eligibility,
  and PR21 enforces them before any automatic acceptance. PR19 intentionally defines no arbitrary
  quiet window.
- First production run: discharged. The Storage solution above exists, and the owner authorized the load.
- `PR20_FULL_ZIP_STREAM_CAP_REQUIRED`: when PR20 performs the full decompressed read of
  `sh_datos_40.csv`, the parser must enforce a runtime decompressed-byte limit while
  streaming. It must not rely solely on `ZipInfo.file_size`. PR19 structural validation
  reads only enough bytes to verify the header and does not discharge this gate. The design
  is resolved in ADR 0011 as `PR20_FULL_ZIP_STREAM_CAP_DESIGN_RESOLVED`: the runtime counter
  is authoritative, the cap is 1 GiB, and `ZipInfo.file_size` is only an early guard. The
  reviewed implementation is merged, so the runtime gate is satisfied.
- The roadmap phrase "June 2026 release" cannot currently be interpreted as a retrievable
  distinct monthly artifact. The current official cumulative file already extends beyond
  June 2026. Before PR21 depends on that phrase operationally, interpret the vertical slice
  as the first observed cumulative snapshot containing Apr–Jun 2026, unless official
  archival evidence later proves a distinct June 2026 artifact snapshot.

## How to update this file

After each PR that materially changes implementation or operational state, replace this snapshot
with the new truth. Do not append a diary, copy logs, duplicate ADRs, or preserve obsolete status.
