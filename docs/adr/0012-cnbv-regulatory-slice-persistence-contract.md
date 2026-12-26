# ADR 0012: CNBV regulatory slice semantics and persistence contract

- Status: Accepted
- Date: 2026-12-25

## Context

ADR 0011 parses the CNBV Banca Múltiple Serie Histórica but leaves the meaning of `saldo`, units,
`period_end`, registration mapping, package eligibility, and persistence to PR21. ADR 0006 forbids
creating a fact while its scope is unknown. PR21 creates the first real facts, so each open meaning
is decided here, with its evidence and with what remains an inference.

## Decision

### Reporting scope from `saldo`

| `saldo` | Reporting scope | Meaning |
|---|---|---|
| `130` | `individual_legal_entity` | The bank without consolidation. |
| `133` | `bank_with_sofom_er` | The bank consolidated only with its regulated SOFOM subsidiaries. |

Evidence: the CNBV guide "CUB R12 A Consolidación, Guía de Apoyo", updated 2026-02-11, defines
these codes in its `cve_tipo_saldo` table, pages 4 to 6 (SHA-256
`eb3a46500286e1d613068a5e313663cd062c80e851e332283dd92fdfb56b8b61`,
<https://www.gob.mx/cms/uploads/attachment/file/1056625/CUB_R12_A_Consolidaci_n_Gu_a_de_Apoyo_Vigencia_202201-actual_Actualizaci_n_11_febrero_2026.pdf>).

Inference, approved by the project owner on 2026-12-25: the `saldo` column of the historical series
uses that same catalog. CNBV does not say so in the series itself. The retained snapshot is
consistent with it: June 2026 system loans are higher under `133` than under `130`.

`133` is never labelled `consolidated`. Consolidation with every subsidiary is a different code
(`136`) that the series does not carry. Any other `saldo` code blocks. The code stays in the source
locator, and `dimensions` stays `{}` because scope already carries the distinction.

### Units and economic time

- `valor` is in Mexican pesos: unit `MXN`, multiplier 1. The CNBV R01 and R12 guides require
  figures in pesos. No value is scaled or converted.
- `periodo` `YYYYMM` is a month. `period_end` is its last calendar day; the R01 guide asks for
  balances at the end of the period.
- Stocks are `instant` facts without `period_start`.
- `40100013` "Resultado neto" is cumulative from January. It is a `duration` fact whose
  `period_start` is 1 January of the same year. In the retained snapshot the four target banks
  restart in January 2026 after their December 2025 balance.
- `economic_date` remains `period_end`, which confirms the ADR 0008 and ADR 0009 candidate.

### Identity

The registration is the exact six-digit CNBV institution code under registration type
`cnbv_institution_code`. Its validity starts in the first month of source evidence: `2000-12-01`,
and `2002-10-01` for Banco Azteca, whose earlier rows are zero. This is the start of evidence, not a
licensing date. Registrations are immutable and cannot overlap, so a shorter validity would block
the later backfill.

A run blocks unless the catalog label of every target institution and concept equals the published
label. A code is never resolved by name.

Mappings were first valid from `2026-01-01`, the fiscal year reviewed here. CNBV states that January 2022
broke comparability, so earlier periods need a reviewed mapping version. The current start date is in
`config/mappings.yml`, and the evidence for each batch is in `docs/qa/cnbv-historical-mappings.md`.

### Definitions publisher

`mbm publish-definitions` projects the validated YAML into the immutable registry and semantic
tables in one transaction. It runs with the definitions owner role, not `service_role`.

- Each version stores its normalized snapshot, SHA-256, and Git SHA. The working tree must match
  that commit for `config` YAML and package code.
- The same version and hash is reused. The same version with a different hash blocks.
- A published head that is missing from YAML, or older in YAML than in the database, blocks.
- A mapping snapshot includes the canonical version it pins, so a new canonical version forces a new
  mapping version.
- The regulator name and the `MXN` unit are reviewed Python constants.

### Package eligibility

A snapshot is not an atomic CNBV publication. Its facts are eligible because every value comes from
one artifact, the historical ZIP, which is internally consistent. The catalogs only confirm the
meaning of codes. All of these must hold:

1. The three artifacts passed structural validation in one observation.
2. Every historical row passed full catalog closure, and the slice matrix is complete.
3. The target catalog labels equal the published labels.
4. The series already contains a month later than the newest target month.

A failure of 1 to 3 blocks fact creation. Without 4, facts are stored and stay pending.

### Facts, revisions, and review

For each logical fact the run compares the parsed value with the current observed head:

| Situation | Result |
|---|---|
| No previous fact | Root fact, accepted by policy when the package is eligible. |
| Same value, any artifact or parser version | No new fact. |
| Different value, different artifact | `SOURCE_REVISION`, pending. |
| Different value, same artifact, new parser or source definition | `EXTRACTION_CORRECTION`, pending. |
| Different value, same artifact and same versions | Determinism error; the run fails. |
| Several observed heads, or the same locator under another registration | The run fails. |

"Artifact" here means the exact bytes. If identical bytes were cataloged again under a new release and
a new parser changes a value, neither supersession type is true and the run fails.

A new version of a CNBV concept has its own key. If facts exist under an earlier version, the run
fails until a reviewed rule says how the two versions continue each other.

The source, scopes, concepts, and institutions must be `active` in their latest version, and the
period comes only from active mappings. If definitions change while a run parses, that run fails.

A successor is never accepted automatically. A person accepts it through a `HUMAN` decision, and the
earlier accepted fact stays publishable until then.

The policy is `cnbv_slice_clean_root`, version `1`. Its `ACCEPT` is inserted in the same transaction
as its fact and only for a fact created in that transaction. An advisory lock per source family
serializes runs. A lost connection therefore leaves both rows or neither, and a rerun finds the fact
and inserts nothing. This is the exactly-once guarantee that the review-decision gate requires, so
no idempotency column is needed.

A human decision names the fact and the head decision it expects to extend. If that head has changed,
or an equal decision is already the head, nothing is inserted.

### Run order

1. Commit the run as `running`.
2. Put the three artifacts in the ArtifactStore and verify them.
3. Commit release, artifacts, and observations.
4. Parse, resolve, and compare.
5. Commit facts, decisions, and the final run status together.

A failure after step 1 marks the run `failed` with a safe code and summary. Stored evidence remains
and is reused. An unchanged release that adds no fact ends as `no_change`.

Ingestion transactions use `set local role service_role`, so runtime privileges apply even when the
connection role is broader.

### Storage capacity

The observed ZIP is 68,899,653 bytes and the production bucket accepts 52,428,800. This ADR does not
change that limit. The run is independent of the ArtifactStore backend, and no production run may
happen until a separately reviewed capacity or transport solution exists. ADR 0017 is that solution.

## Invariants

- No fact exists without a published scope, unit, concept, registration, artifact, and run.
- A rerun over the same evidence creates an audited run and zero facts, decisions, or definitions.
- Only policy-eligible root facts are accepted without a person.
- `raw_value` keeps the exact source text and `parsed_value` is exact.

## Consequences

Both scopes are stored and only `individual_legal_entity` maps to canonical concepts, so canonical
observations and the first metric cannot mix perimeters. If CNBV later contradicts the inferred
`saldo` catalog, the affected decisions are revoked and corrected facts are published under a
reviewed change.

## Rejected alternatives

- Dropping `133`: it discards evidence that the parser already retains.
- Naming `133` `consolidated`: it claims a wider perimeter than the evidence.
- A new fact per snapshot when the value is unchanged: a cumulative source would duplicate history
  every month.
- Accepting revisions automatically: ADR 0004 forbids accepting ambiguity.
- Adding an idempotency column: the single transaction already gives the guarantee.
