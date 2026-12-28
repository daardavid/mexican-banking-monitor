# Editorial configuration

These `schema_version: 2` files are the Git-reviewed editorial authority for Regulatory Data Core
v1 definitions. Python remains executable authority; configuration never executes formulas, SQL,
templates, or arbitrary transformation text.

- `sources.yml` owns source metadata, non-secret endpoints, formats, roles, and symbolic adapters.
  An endpoint with `kind: artifact` names one exact official file URL that discovery observes.
  It must declare `artifact_role`, the identifier of the file's role in the source package, and
  `artifact_format`, which must be one of the source's `formats`. Roles are unique within a
  source. Other endpoint kinds, such as `landing_page`, are human provenance and must not declare
  either field.
- `institutions.yml` keeps MONITOR identity separate from regulatory registrations, aliases, and
  explicit cohort memberships. Each institution definition carries `definition_version`. Alias
  overlap uses the canonical Python normalizer `" ".join(value.split()).casefold()`; PostgreSQL
  stores that supplied value and does not reimplement Unicode case folding. Same-institution,
  same-cohort overlapping memberships are rejected; different cohorts may overlap.
- `reporting_scopes.yml` owns the evidence-controlled scope registry.
- `concepts.yml` owns MONITOR canonical concepts, not source regulatory taxonomy.
- `mappings.yml` owns source concepts and their versioned bridge to canonical concepts.
- `metrics.yml` owns descriptive metric contracts and symbolic Python implementation keys.
- `analytics.yml` owns versioned contracts for pure analytical views derived from the public
  metrics contract (`percentiles`, `rankings`, `drivers`, and `alerts`). These definitions are
  validated in the bundle and versioned in Git, and are not published to the database (ADR 0019,
  ADR 0020, ADR 0021).
- `saver_alerts.yml` owns the draft saver alert rules and `excluded_subject_codes`
  (aggregate subjects removed before every rule and digest), validated by
  `mbm validate-config` (ADR 0025). `came_public_dates.csv` and `known_closures.csv`
  hold only the CAME public dates (printed, or inferred in two cases) and closures
  documented in `docs/qa/came-before-closure.md`.
- `savings_rates.yml` owns advertised savings-rate sources, institutions, products, bounded
  rate/GAT/required evidence patterns, required `context_fingerprints` for every evidence
  passage of a readable product (reviewed skeleton hashes; `mbm savings-rates-context` prints
  current fingerprints and skeleton text for review without writing YAML), optional
  document-link discovery, literal warning exceptions (`expected_warnings`), bounded neighbour
  windows (`guard_until`), and link-only reasons; no rate value is stored there (ADR 0026,
  `docs/operations/savings-rates.md`). Conditions, evidence numbers, literal gaps, fingerprint
  shape, and warning exceptions are cross-checked by validation. It is validated by
  `mbm validate-config` when present.

Run `uv run --no-sync mbm validate-config` from the repository root to parse every required file
with duplicate-key-safe YAML, validate strict Pydantic contracts, and validate cross-references as
one deterministic bundle. Unsupported versions and unknown or extra fields fail closed.

Institutions, regulatory concepts, and mappings hold only curated source evidence. Regulatory concept
codes are exact source codes and may be all digits, so quote them. An
active metric must name an implementation registered in
`src/mx_bank_monitor/domain/metric_engine.py`. A change to that implementation needs a new metric
`definition_version`.
Validity endpoints are dates and are treated as inclusive for deterministic overlap validation.
Unit fields are opaque measurement-unit codes for the future registry; a unit record will separately
define its dimension, optional currency, and exact multiplier.

Regulator, country, and sector remain code fields; whole-bundle validation enforces the current
`cnbv` / `MX` / `banca_multiple` product boundary. Adapter, metric implementation, and mapping
transformation keys are reusable Python references, not editorial definition identities.

Current YAML keeps the head of every published canonical concept identity and the head of every
published mapping identity. A retired head stays explicit in current YAML. Absence from current
YAML never means retirement. Older non-head versions may be omitted from current YAML once they
have been published, because Git history and immutable database snapshots preserve them. The
definitions publisher must fail closed when a published identity head is missing.
