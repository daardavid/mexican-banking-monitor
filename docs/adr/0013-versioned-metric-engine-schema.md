# ADR 0013: Versioned metric engine schema

- Status: Accepted
- Date: 2026-12-25

## Context

The roadmap requires metrics whose definition, code, and inputs can be rebuilt, and ADR 0006 requires
exact scope equality between inputs. PR22 creates the tables. PR23 publishes and calculates the first
metric. This ADR fixes what the database guarantees by itself and what the writer must do.

## Decision

### Definitions

`metrics.metric_definitions` holds the stable `metric_code`.
`metrics.metric_definition_versions` holds one immutable version: label, methodology, lifecycle,
implementation key, scope rule, frequency, output unit, display, rounding, snapshot, hash, and Git
SHA. The label lives in the version, as it does for canonical concepts, so a rename is a version.

`metrics.metric_definition_version_inputs` declares each input role with its canonical concept and
scope. Under the `exact` rule every input must have the scope of its version. A composite foreign
key enforces this, so a definition with mixed scopes cannot be stored. The version also stores its
`input_count`, checked at commit, so an input can neither be missing nor be added later.

Whether two concepts may be combined is a methodology decision of the definition. The database does
not require all inputs to share a unit or a period kind.

Only values that the YAML contract accepts today are allowed. Annualization and other scope rules
have no column yet. A metric that needs one adds it with its own migration.

### Runs

`metrics.calculation_runs` moves from `pending` to `running` to `succeeded`, `failed`, or
`no_change`, and a finished run cannot change. `knowledge_cutoff` states what the run was allowed to
know and cannot be in the future. The database counts the observations. A `failed` or `no_change` run
has none, so a writer must insert all observations of a run and its final status in one transaction. A
run finishes only in a `READ COMMITTED` transaction, because an older snapshot could miss rows.

### Observations

An observation is identified by definition version, institution, `period_end`, and `input_set_hash`.
Scope is part of the version. Repeating a calculation over the same inputs finds the existing row.

- `metric_value` has the domain of `numeric(38,18)`, enforced by checks. The typed column would
  round extra digits silently, with a rule other than `ROUND_HALF_EVEN`.
- The value cannot have more decimal places than its version declares.
- `period_end` is the last day of a month, because `monthly` is the only frequency.
- `comparability` is the weakest comparability among the inputs.
- `knowledge_cutoff` is read from the run and is not copied.
- `predecessor_metric_observation_id` is optional and stays in the same series. It names the
  observation stored just before the new one. It does not decide which observation is current: if a revision
  is accepted and later revoked, the earlier observation is valid again and is reused. The serving
  layer decides currency from the inputs.

### Inputs

Each input row names the exact reported fact and mapping version. On insert the database requires the
declared role, the institution, period, and scope of the observation, and the unit and period kind of
the declared concept. The mapping version
must be active, cover the period, link that fact's concept to the declared canonical concept, and
have no transformation.

At commit the database requires exactly one input per declared role and recomputes the hash:

```text
sha256 over UTF-8 lines "role:ordinal:reported_fact_id:concept_mapping_version_id",
sorted by role (byte order) and ordinal, joined by "\n" without a final newline
```

`input_ordinal` is always 1 for now. It is in the key because aggregated metrics such as market share
will need several facts for one role.

### What the writer must guarantee

The database does not check that a fact was publishable at the cutoff, that the mapping version was
the decisive one, or that the metric version was the latest. `metrics` must not depend on `serving`.
The engine reads `semantic.canonical_observations_v1`, which applies those rules, and creates no
observation when an input is missing, duplicated, or has a zero denominator.

### Access

All tables have row level security and no policy. `service_role` can read everything, insert runs,
observations, and inputs, and update only the status and error of a run. It cannot write definitions:
the publisher uses the owner role. No other role has access. Definitions, observations, and inputs
reject updates and deletes.

## Consequences

- A wrong scope, a missing input, or a false hash cannot be committed, even by a faulty writer.
- A new formula, rounding, or input requires a new version.
- Metrics that use several periods or institutions need a migration that relaxes the input rules
  (addressed in [ADR 0018](0018-metric-input-addressing.md)).

## Rejected alternatives

- One table with inputs as JSON: foreign keys could not protect the lineage.
- A `numeric(38,18)` column: it rounds instead of refusing.
- Marking the current observation with a flag or by the predecessor chain: revocations would make it
  false.
