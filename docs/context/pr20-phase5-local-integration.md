# PR20 Phase 5 local integration proof

This is a local integration proof against the retained observed snapshot. It is not
publication evidence, and publication eligibility is not established. No network retrieval
was performed. CNBV was not contacted.

The production operation was `parse_three_period_slice` on an `ObservedRelease` built from
the retained artifact bytes through `CnbvPortfolioAdapter.validate`. The historical member
was read through the bounded raw-DEFLATE stream. The parser was not altered to fit the
snapshot.

## Snapshot

- Release identity: `d9d182a99f26b3c37254f345552e43acf5febf85996ffb9ff49d043fef57ae00`
- Identity scheme: `cnbv_portfolio.observed_artifact_set.v1`
- `historical_series_data` SHA-256:
  `33b0bd2e92b801f796b326d176ca9ddc75118a2024b290d319d3315bea773b5a`
- `concept_catalog` SHA-256:
  `2d79847658d9cdd0cb9d63f1c56e454cdde487253e3832fc01e3e67a74f4e0f9`
- `institution_catalog` SHA-256:
  `b80c2cc8d5c4760b589d307c0a581f6418d829e44d5e83e82b4861062bf229a8`
- Member: `sh_datos_40.csv`
- Decompressed size: 584,795,606 bytes
- CRC-32: `94ab2e11`
- Concept catalog rows: 641
- Institution catalog rows: 82

## Production result

Validated locally on 2026-10-06.

- Historical data rows: 13,964,445
- 72 selected rows
- `source_period_min.raw`: `200012`
- `source_period_max.raw`: `202607`
- Selected concept catalog rows: 3
- Selected institution catalog rows: 4
- Conceptual combinations: 36
- Each combination has saldo codes `130` and `133`
- Selected blank `valor` count: 0
- Wall-clock time around the production call: 175.398 seconds
- Process peak working set measured immediately after that call: 120,610,816 bytes
- The timing and memory figures are observational. They are not a performance gate.

The normalized selected identity and raw-token digest is
`636cab34598579d4c2e6e2b7c093cd0ab53b2d7f438e721f7b49def3a1a7ea94`.
The same digest is stored on the committed parser compatibility fixture. The fixture parse
reproduces it. Raw financial tokens stay in that fixture manifest and are not repeated here.

No reporting scope, unit, `period_end`, canonical institution, or canonical concept was
created.

## Fixture

`tests/fixtures/cnbv/pr20/` holds a parser compatibility fixture derived from this snapshot.
The historical member rows and catalog subset rows are real-derived. The fixture ZIP is a
deterministic DEFLATE test container, not the source ZIP. The full historical ZIP, the
decompressed historical CSV, and the full catalogs are not stored in the repository.
