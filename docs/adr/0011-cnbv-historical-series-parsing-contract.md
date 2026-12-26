# ADR 0011: CNBV historical series parsing contract

- Status: Accepted
- Date: 2026-10-04
- Acceptance: accepted and frozen on the PR20 feature branch `feat/cnbv-three-period-parser`.
  It is not yet frozen on `main`; `main` contains this ADR only after that branch merges.

## Context

PR19 (ADR 0010) discovers the `cnbv_portfolio` package, retrieves its three required artifacts,
and validates their structure. Each artifact is held as immutable, SHA-256-verified bytes in a
`ValidatedArtifact`, and the package is an `ObservedRelease`. PR19 structural validation reads only
enough of `sh_datos_40.csv` to verify its header. ADR 0010 assigns parsing of periods,
institutions, concepts, values, and the covered period to PR20, and persistence and publication
eligibility to PR21.

The roadmap row for PR20 asks for a parser for Apr–Jun 2026 "with validated scope/provenance"
over four entities and three concepts. A read-only source spike over the snapshot that PR19
observed found three problems. The historical series carries an undocumented `saldo` dimension
with two codes. The natural four-field key is not unique. No official CNBV document defines
`saldo`, the units of `valor`, or the time meaning of `periodo`. ADR 0006 forbids treating an
unknown scope as `individual_legal_entity`.

This ADR freezes the PR20 parsing contract. It keeps three things separate: the normative
contract (Decision), the evidence that justified it (Observed evidence), and the semantics that
remain open (Unresolved semantics).

## Decision

Everything in this section is the NORMATIVE CONTRACT for PR20.

### Responsibility and non-goals

PR20 owns, for the CNBV Banca Múltiple Serie Histórica source:

- source syntax;
- source row identity;
- bounded decompression;
- exact numeric parsing;
- catalog referential integrity;
- source selection for the reviewed vertical slice;
- source provenance.

PR20 does not own:

- reported facts, semantic mappings, or reporting scope;
- units, `period_end`, `economic_date`, or YTD conversion;
- publication eligibility or package consistency;
- persistence, the ArtifactStore, or Storage upload;
- review decisions or canonical observations;
- metrics, backfill, or the dashboard.

PR20 parsing consumes artifacts that PR19 already retrieved and verified. It performs no
retrieval, persistence, ArtifactStore call, or Storage upload.

### Roadmap interpretation: validated provenance, not validated scope

For PR20, the roadmap phrase "validated scope/provenance" means:

- validated provenance: yes;
- validated source row identity: yes;
- validated source dimension code: yes;
- validated reporting scope: no.

PR20 asserts no reporting scope. It never derives `individual_legal_entity`, or any other scope,
from `saldo` code `130` or `133`. It does not attach the `reporting_scope_codes` declared for
`cnbv_portfolio` in `config/sources.yml` to parsed rows. This is deliberate compliance with
ADR 0006. The meaning of `saldo` is a PR21 hard gate for fact creation.

### Input boundary

- The three-period use case accepts an `ObservedRelease`.
- Each role parser accepts a `ValidatedArtifact` for its role.
- The generic ZIP layer accepts immutable archive bytes plus validated member metadata. It may use
  `memoryview` internally.
- PR20 adds no Storage or seekable-stream abstraction. PR19 already supplies immutable
  SHA-256-verified bytes. PR28 may refactor this boundary if a real Storage-streaming
  requirement appears.

### Bounded raw-DEFLATE member stream

A generic raw-DEFLATE layer reads the historical member in this order:

1. Read the central directory. Require exactly one member, named `sh_datos_40.csv`.
2. Validate the local header at the offset the central directory records. Its signature, name,
   method, flags, CRC-32, compressed size, and uncompressed size must match the central
   directory.
3. Take the exact compressed member range. It must lie inside the archive and end exactly where
   the central directory starts.
4. Decompress that range with `zlib.decompressobj(-15)`, feeding bounded input chunks and
   requesting bounded output per call.
5. Count decompressed bytes at runtime, before any block is exposed.
6. Compute CRC-32 over the decompressed bytes.
7. Check the end-of-stream postconditions.
8. Require the counted size to equal the advertised size.

Only compression method 8 (DEFLATE) is supported. Each of these is unsupported layout drift:

- any other method;
- an encryption or data-descriptor flag;
- any general-purpose flag bit other than the DEFLATE option bits 1 and 2;
- a ZIP64 structure;
- any member set other than the single expected member.

The decompressed-byte cap is 1,073,741,824 bytes (1 GiB). This reuses the existing
`ZIP_MEMBER_MAX_UNCOMPRESSED_BYTES`.

- The runtime decompressed-byte counter is authoritative.
- `ZipInfo.file_size` (the advertised size) is only an early guard: an advertised size above the
  cap fails before decompression starts.
- A decompressed count equal to the cap passes.
- If a block would take the count above the cap, decompression fails before that block is
  exposed.

All of these postconditions must hold:

- the decoder reached end of stream;
- there is no `unused_data`;
- there is no `unconsumed_tail`;
- every compressed byte in the member range was consumed;
- `flush()` produces no remaining bytes;
- the counted size equals the advertised size;
- the CRC-32 matches.

Any `zlib.error` is a member integrity failure. After any failure, no partial successful result
escapes.

Gate terminology: this ADR resolves the design of `PR20_FULL_ZIP_STREAM_CAP_REQUIRED`, recorded
as `PR20_FULL_ZIP_STREAM_CAP_DESIGN_RESOLVED`. The runtime gate is not operationally satisfied
until the implementation and its tests exist.

### Physical CSV contract

The historical member `sh_datos_40.csv` must meet all of the following:

- ASCII only, with no BOM and no NUL.
- CRLF line terminators only, a required final CRLF, and one physical line per record.
- No blank rows, multiline records, trailing delimiters, or edge whitespace.
- A header line exactly equal to `"sector","idconcepto","entidad","periodo","saldo","valor"`,
  which is PR19 `HISTORICAL_SERIES_HEADER`.
- The fixed field layout below.

`sector`, `idconcepto`, and `saldo` are unquoted. `entidad` and `periodo` are quoted. `valor` is
either an unquoted number or a quoted empty `""`. The grammar, with `DEC` and `SCI` defined under
"Measurement value" below:

```text
row        = sector "," idconcepto "," DQUOTE entidad DQUOTE "," DQUOTE periodo DQUOTE ","
             saldo "," valor CRLF
sector     = "40"
idconcepto = 8 ASCII digits
entidad    = 1 to 6 ASCII digits
periodo    = [1-9][0-9]{3}(0[1-9]|1[0-2])
saldo      = "130" | "133"
valor      = DQUOTE DQUOTE | DEC | SCI
```

A physical line, including its CRLF, is at most 256 bytes. A line that exceeds the limit fails
closed before unbounded buffering: the reader never buffers more than the limit while it looks
for a terminator. Line numbers are physical: the header is line 1, and the first data row is
line 2.

PR20 does not use a permissive generic CSV dialect parser. Low-level helpers are allowed, but the
strict source layout is authoritative.

The concept catalog `cat_conceptos_40.csv` and the institution catalog
`cat_instituciones_40.csv` follow the same strictness:

- Strict UTF-8, with no BOM and no NUL.
- CRLF line terminators and a required final CRLF.
- The exact PR19 header for each role.
- Fixed quoting per column. In the concept catalog, only `descripcion` is quoted. In the
  institution catalog, `entidad`, `nombre_entidad`, and `nombre_grupo` are quoted.
- Unquoted catalog columns are ASCII digit tokens.
- Quoted catalog fields contain no double quote, CR, or LF.

### Source identifiers

Every identifier is kept as an exact string. PR20 applies no integer normalization, no
zero-padding transformation, no trimming, and no case folding.

- `sector` is `"40"`.
- `idconcepto` is 8 ASCII digits.
- `entidad` is 1 to 6 ASCII digits. Leading zeros are significant.
- Concept catalog identity is `(sector, idconcepto)`.
- Institution catalog identity is `(sector, entidad)`.

### Source period

`periodo` is parsed as `SourcePeriod(raw, year, month)` using the grammar
`[1-9][0-9]{3}(0[1-9]|1[0-2])`.

- PR20 creates no `period_end`, `economic_date`, or `period_start`.
- It never reinterprets `202606` as a calendar date.
- It assigns no instant date and performs no YTD conversion.

The result reports the observed range as `source_period_min` and `source_period_max`, both
`SourcePeriod` values. PR20 does not populate the date-valued `covered_period_start` and
`covered_period_end` of `DiscoveredRelease`. Under ADR 0010 those fields remain null, and their
date convention is a PR21 concern.

### Measurement value

`valor` is the measurement token, parsed as `SourceNumber(raw: str, value: Decimal)`.

- `value` is constructed directly from the raw token.
- Parsing never uses `float`, never rounds, and never quantizes.
- Float-like source artifacts such as `62516525208.00001` are never normalized. The raw token
  and the exact `Decimal` value are both preserved.
- The quoted empty token `""` means `None`. It is not zero, and the row is not skipped.
- Negative zero fails closed.

The lexical grammar is:

```text
DEC   = -?(0|[1-9][0-9]*)\.(0|[0-9]*[1-9])
SCI   = -?[1-9](\.[0-9]*[1-9])?e-[0-9]{2}
valor = "" | DEC | SCI
```

This is the strict grammar of the reviewed Serie Histórica Banca Múltiple snapshot, not a
declaration of every possible CNBV numeric syntax. Future producer-format drift fails closed.

### Source dimension `saldo`

`saldo` keeps its source name. It is not a financial balance; it is an opaque source dimension
code.

- It is an exact string. The reviewed allowed set is `{"130", "133"}`.
- Any other code fails closed as source layout drift and is never accepted automatically.
- Both codes are preserved. PR20 never filters them, collapses them, or chooses between them.
- `saldo` is never renamed to a scope term such as `scope`, `reporting_scope`,
  `consolidation_scope`, `statement_scope`, or `individual_or_consolidated`.

The semantic meaning of `saldo` is unresolved, and this contract assigns no meaning to either
code.

### Source row model and identity

The source row is `HistoricalSeriesRow` with these fields:

- `line_number`
- `sector: str`
- `idconcepto: str`
- `entidad: str`
- `periodo: SourcePeriod`
- `saldo: str`
- `valor: SourceNumber | None`

Only `valor` can be absent.

The source row identity is the five-field key `(sector, idconcepto, entidad, periodo.raw, saldo)`,
compared as exact strings.

- The four-field key `(sector, idconcepto, entidad, periodo)` is explicitly not unique, and it is
  not an identity.
- `valor` is measurement data, not part of identity.
- PR20 never deduplicates rows and never chooses a winner.
- PR20 enforces five-field uniqueness over every row it retains.
- A duplicate five-field identity fails closed.

### Catalog contract and referential closure

Every historical entity key must resolve exactly once in the institution catalog, and every
historical concept key must resolve exactly once in the concept catalog, across the full member.

- This is referential closure only. It does not imply package publication eligibility,
  regulatory definition publication, or semantic mapping; those remain PR21.
- Duplicate, missing, or ambiguous catalog keys fail closed, as does any historical key without
  exactly one catalog match.
- A blank key cannot satisfy the strict catalog grammar, so it fails as row syntax.
- Catalog labels are preserved verbatim; descriptions are never trimmed.
- Labels are never identity.

### Layers: parser, selector, use case

The layers are separate, in this order:

1. the ZIP stream layer;
2. the historical-series parser;
3. the catalog parser and referential validation;
4. a generic source selector;
5. the PR20 three-period use case.

The low-level parser contains no target institutions, concepts, or periods. The selector accepts
explicit sets of exact source identities and preserves source order. The reviewed fixed
vertical-slice selection lives only in the three-period use-case module.

### Reviewed vertical slice

The target periods are `202604`, `202605`, and `202606`.

The target institutions are source identities, not internal identifiers. PR20 does not turn the
Banorte or Banregio labels into legal names, and PR21 owns regulatory and legal identity mapping.
The labels below are verbatim catalog labels for readability, not identity.

- `("40", "040012")`: BBVA México
- `("40", "040072")`: Banorte
- `("40", "040127")`: Banco Azteca
- `("40", "040058")`: Banregio

The target concepts are reviewed PR20 source selections, not canonical semantic mappings. PR21
owns the formal mapping.

- `gross_loans` candidate: `("40", "40100185")`, "Cartera de crédito con riesgo de crédito".
  This concept excludes deferred items and loan-loss allowance components that sit outside it.
- `traditional_deposits` candidate: `("40", "40100085")`, "Captación tradicional". This concept
  includes issued debt securities.
- `net_income_ytd` candidate: `("40", "40100013")`, "Resultado neto".

The slice has 4 institutions × 3 concepts × 3 periods = 36 target combinations. Every
combination must satisfy all of the following:

- its exact `saldo` code set is `{"130", "133"}`;
- it has exactly one row per five-field source identity;
- every target `valor` is non-blank.

The expected raw slice is therefore 72 rows, with no missing combinations. PR20 never collapses
the two codes or chooses between them.

Each target institution and target concept must resolve exactly once in its catalog.

### Result and provenance

PR20 returns an immutable complete result, and only after all of these pass:

- the entire historical member has been consumed;
- every decompression postcondition has passed;
- catalog referential closure has passed;
- target slice validation has passed.

There is no partial public iterator, and no caller can consume rows before the final integrity
checks pass.

Provenance is recorded once per result:

- release identity and identity scheme;
- artifact SHA-256 identities and the member name;
- runtime decompressed byte count and data row count;
- `source_period_min` and `source_period_max`;
- the selected catalog rows;
- the selected historical rows.

Rows carry only their physical `line_number` as a source locator. Artifact provenance is never
repeated on each row.

### Source order

The parser and the selector preserve source order. The observed ascending order of the reviewed
file is evidence only:

- it is not identity;
- it is not required by this contract;
- it is never restored by silent sorting.

Any sorted projection must be explicit.

### Error vocabulary

PR20 reuses the PR19 hierarchy, keeps `DiscoveryError` unchanged, and adds this minimum
vocabulary.

ZIP stream layer:

- `ArtifactDecompressedSizeError`
  - Parent and code: `ArtifactContentError`, `artifact_decompressed_size_exceeded`.
  - Raised when the advertised or counted decompressed size exceeds the cap.
- `ArtifactMemberIntegrityError`
  - Parent and code: `ArtifactContentError`, `artifact_member_integrity_failed`.
  - Covers local and central header mismatch, compressed range violations, `zlib` errors,
    end-of-stream postconditions, size mismatch, and CRC-32 mismatch.
- Existing `SourceLayoutDriftError`
  - Parent and code: `ArtifactContentError`, `source_layout_drift`.
  - Continues to own unsupported physical and source layout drift.

Historical-series and catalog parsers:

- `SourceRowInvalidError`
  - Parent and code: `SourceLayoutDriftError`, `source_row_invalid`.
  - Covers row syntax, physical format, an over-length line, an unknown `saldo` code, and
    negative zero.
- `SourceRowIdentityAmbiguousError`
  - Parent and code: `ArtifactContentError`, `source_row_identity_ambiguous`.
  - Used only for ambiguous or duplicate historical-series source row identity, never for
    catalog keys.

Catalog keys and referential closure:

- `CatalogJoinError`
  - Parent and code: `ArtifactContentError`, `source_catalog_join_failed`.
  - Covers a duplicate, missing, or ambiguous catalog key, and a historical key with no exact
    catalog match.

Three-period use case:

- `SourceSliceError`
  - Parent and code: `DiscoveryError`, `source_slice_invalid`.
  - Base of the use-case branch.
- `SourceSliceIncompleteError`
  - Parent and code: `SourceSliceError`, `source_slice_incomplete`.
  - Covers a missing target combination, a missing required `saldo` code, a blank target `valor`,
    and a target source code absent from the reviewed selection or catalog contract.

Error summaries are secret-safe, pass through `sanitize_summary`, and respect the existing code
and summary bounds. A summary may name the artifact role, line number, field, and reason. It
never echoes raw financial values.

### Offline fixture

Implementation may add a minimal real-derived parser fixture. It contains:

- the 72 exact reviewed slice rows;
- about 8 bounded distractor rows: an aggregate entity, a group aggregate, an alternative
  concept, an out-of-window period, a blank `valor`, a scientific `valor`, and a
  float-artifact-looking `valor`;
- only the necessary catalog subset.

Its manifest records the source snapshot identity, the artifact SHA-256 values, the member name,
and the original source line numbers. It states: parser fixture, not publication evidence.

The full historical ZIP, the decompressed CSV, and the full catalogs are never committed.
Parser tests are offline.

## Observed evidence

This section is OBSERVED EVIDENCE from the reviewed snapshot. It is not normative and not a
universal CNBV guarantee. The normative contract fails closed when a future artifact departs from
it.

### Snapshot

The PR20 evidence snapshot is byte-for-byte identical to the snapshot PR19 observed. Its release
identity is `d9d182a99f26b3c37254f345552e43acf5febf85996ffb9ff49d043fef57ae00` under
`cnbv_portfolio.observed_artifact_set.v1`.

Artifact SHA-256 values:

- `historical_series_data`: `33b0bd2e92b801f796b326d176ca9ddc75118a2024b290d319d3315bea773b5a`
- `concept_catalog`: `2d79847658d9cdd0cb9d63f1c56e454cdde487253e3832fc01e3e67a74f4e0f9`
- `institution_catalog`: `b80c2cc8d5c4760b589d307c0a581f6418d829e44d5e83e82b4861062bf229a8`

The development evidence is retained outside Git.

### ZIP

- The ZIP is 68,899,653 bytes and has one member, `sh_datos_40.csv`.
- It uses method 8, with flags `0x0000` in both headers.
- There is no data descriptor, encryption, ZIP64, or extra field, and local and central metadata
  match.
- The compressed range is 68,899,525 bytes and ends exactly where the central directory starts.
- The CRC-32 is valid.
- The advertised and runtime-counted sizes are both 584,795,606 bytes, about 54% of the cap.

On the real artifact:

- a cap equal to the actual size passed;
- a cap one byte smaller failed at the early guard with zero bytes decompressed;
- with the early guard disabled, a cap one byte smaller failed at the runtime counter before the
  crossing block was exposed.

### CSV

- There are 13,964,445 data rows after the exact header.
- Every row is ASCII, every line ends in CRLF, and quoting is fixed on every row.
- The longest line is 55 bytes, including CRLF.
- `sector` is always `40`.
- `entidad` has width 6 for 75 entities, width 1 for the total aggregate `5`, and width 2 for the
  group aggregates `59` to `64`.
- Periods run from `200012` through `202607`: 308 contiguous months, with no invalid token.

### Row identity and `saldo`

- `saldo` is `130` on 6,971,610 rows and `133` on 6,992,835 rows. No other value occurs.
- The four-field key yields 6,994,143 unique keys and 6,970,302 duplicate groups. Each group has
  exactly two rows, and there are no exact duplicate rows.
- The five-field key is unique: 13,964,445 keys for 13,964,445 rows.
- Two independent exact checks prove that uniqueness:
  - a partitioned comparison of full key bytes;
  - a pass that found the rows strictly ascending by `entidad`, `periodo`, `saldo`, and
    `idconcepto` with zero violations.

### Values

- 10,784,080 `valor` tokens are numeric, and 3,180,365 are the quoted empty `""`.
- No unquoted blank or negative zero occurs.
- 15,268 tokens are scientific, with exponents `-05` through `-08`.
- The strict grammar accepts every observed token.
- Tokens look like shortest-form binary float output, for example `62516525208.00001`.

### Catalogs

- The concept catalog has 641 rows and 641 unique keys, with no duplicate and no blank key.
- The institution catalog has 82 rows and 82 unique keys, with no duplicate and no blank key.
- Both historical joins are exact, with 0 unmatched and 0 ambiguous keys.
- 21 concept descriptions carry trailing spaces.
- Labels repeat: 641 concepts share 192 distinct descriptions, and one institution label appears
  under two codes.

### Slice

- All 72 target rows are present and numeric.
- Within the target window, the two `saldo` codes differ materially only for Banregio. Its
  `40100185` value at `202604` differs by about 6.8% between the codes.

### Concept nature

- `40100185` and `40100085` sit in the balance-sheet block and satisfy exact hierarchy checks.
  Both are stock-like, balance-sheet source concepts.
- `40100013` has strongly corroborated YTD behavior:
  - its December value equals the 12-month-sum companion `40200015` in 1,708 of 1,708 cases;
  - the rolling 12-month identity holds in 19,440 of 19,440 cases.

### Official notes

The CNBV notes document defines neither `saldo`, nor the units or currency of `valor`, nor the
time meaning of `periodo`. It documents a January 2022 change of accounting regime and states that
the series is not comparable across that break.

### Performance

A production-like strict parse of the full member took about 17 seconds, at a peak of about
92 MiB, on the development machine.

## Unresolved semantics

These are UNRESOLVED SEMANTICS. PR20 does not resolve any of them, and each remains a PR21 hard
deferral:

- the meaning of `saldo` `130`;
- the meaning of `saldo` `133`;
- mapping either code to a reporting scope;
- the `individual_legal_entity` scope for this source's rows;
- `period_end`, `economic_date`, and registration-period behavior;
- source units and currency interpretation;
- formal YTD semantics, including formal acceptance of the temporal nature of the three slice
  concepts;
- canonical concept mapping, including the `40100185` and `40100085` caveats;
- institution and legal registration mapping;
- package consistency and publication eligibility;
- the definitions publisher;
- reported facts, fact identity, and fact locators;
- review decisions, canonical observations, and revisions;
- comparability, including the January 2022 comparability break;
- Storage upload.

The vertical slice is drawn from the first observed cumulative snapshot containing Apr–Jun 2026.
It is not an official June 2026 release.

The Storage gate is unchanged:

- The observed ZIP is 68,899,653 bytes.
- The current effective/default Storage limit is 52,428,800 bytes, so the ZIP is 16,470,853 bytes
  over the limit.
- PR20 makes no Storage configuration change, no Supabase plan change, no upload, and no
  multipart upload.

## Invariants

- The runtime decompressed-byte counter is authoritative, and the cap is 1 GiB.
- No partial result escapes after any failure.
- Source row identity is `(sector, idconcepto, entidad, periodo.raw, saldo)`. `valor` is never
  identity.
- `saldo` is an opaque source dimension code from `{"130", "133"}`, and both codes are preserved.
- PR20 asserts no reporting scope, no unit, no `period_end`, and no `economic_date`.
- `valor` keeps its raw token and an exact `Decimal`. It is never `float`, and it is never rounded
  or normalized.
- Identifiers are exact strings. Labels are verbatim and never identity.
- Referential closure is exact across the full member.
- The reviewed slice is exactly 36 combinations and 72 rows.
- Source order is preserved, and nothing is silently sorted.

## Consequences

PR20 can deliver an exact, bounded, auditable parse of the real source without deciding any
semantic question.

- Any producer-format change, new `saldo` code, numeric syntax drift, or catalog inconsistency
  stops processing and requires a reviewed contract change. False alarms on benign format changes
  are accepted as the cost of failing closed.
- PR21 cannot create facts from this source until it resolves the meaning of `saldo` and the
  temporal and unit semantics.
- Downstream layers inherit exact raw tokens, including float-artifact digits. Any rounding
  policy is a reviewed downstream decision, never a silent parser behavior.
- Holding the archive in memory remains acceptable at the observed size. A Storage-streaming
  requirement is left to PR28.

## Rejected alternatives

- Treating the four-field key as identity, deduplicating `saldo` variants, or choosing a winner
  between them.
- Renaming `saldo` to a scope term, or mapping `130` or `133` to a reporting scope in PR20.
- Propagating the source configuration's declared reporting scope onto parsed rows.
- Relying on `ZipInfo.file_size` or `zipfile` member streaming as the decompression bound.
- A permissive generic CSV dialect parser, or a broad numeric grammar.
- `float`, rounding, quantizing, or normalizing float-like tokens.
- Converting source periods into dates, or populating `period_end` in PR20.
- Normalizing identifiers to integers, trimming labels, or matching by label.
- Enforcing the observed source order as a contract, or sorting silently.
- A public row iterator, or any partial result.
- Repeating artifact provenance on every row.
- A Storage or seekable-stream input abstraction in PR20.
- Committing the full source artifacts as test fixtures.
- Placing the target institutions, concepts, or periods in the low-level parser.

## Amendment — 2026-12-26: fixed row layout

The CNBV file generated on 2026-11-27 writes its rows in another layout. The header, columns, identity,
order, catalog layouts, and concept catalog did not change. The institution catalog now has 83 rows
instead of 82. The parser failed closed on it. A full scan of its 14,195,487 rows,
from `200012` through `202610`, found one regular layout:

```text
row   = sector "," idconcepto "," DQUOTE entidad DQUOTE "," periodo "," saldo "," valor CRLF
valor = "" | FIXED
FIXED = -?(0|[1-9][0-9]*)\.[0-9]{5}
```

- `periodo` has no quotes. A missing value is an empty field and still means `None`.
- Every number has exactly five decimals, and no scientific token occurs.
- 14 tokens are `-0.00000`, consistent with a tiny negative value after rounding. The raw text is kept
  and the value is zero. Negative zero still fails in the first layout.
- A magnitude below 0.000005, which the first layout wrote as a scientific token, now reads as zero.

The parser accepts both layouts. The first data row fixes the layout of the file, and a row in the other
layout fails closed.

Of the 79 rows kept in the test fixture, 74 numbers are equal to five decimals, 1 value is missing in both
files, and 4 numbers differ by 0.00002 pesos or less. No production fact exists yet, so nothing needs a
revision. The parser version does not change, because a file in the first layout gives the same result.
