# CNBV historical mappings: evidence per batch

A mapping may cover an earlier year only when the CNBV line means the same thing in that year. Three
checks support each batch. All use the source file described in `docs/qa/cnbv-backfill-pilot.md`.

## Checks

1. **Accounting regime.** The notes of the CNBV monthly bulletin say that the current accounting criteria
   apply from 1 January 2022. The notes of June 2025, December 2025, and June 2026 name no later change for
   these lines. Footnote 1 of the sheet `Portadilla II` also defines total loans in the same way on the three
   dates: stages 1, 2, and 3 plus fair value.
2. **Arithmetic integrity.** Every total equals the sum of the same published components, with no difference, for
   the four target banks, both `saldo` codes, and every month of the batch. This
   finds a broken or partial series, but it does not prove comparability: the sums also hold in 2021, before
   the criteria changed.
3. **Bulletin.** The consolidated values (`saldo` 133) equal the official bulletin on the compared dates. The
   mappings use the individual bank (`saldo` 130). For BBVA México, Banorte, and Banco Azteca both figures are
   equal in every month since January 2025, so the bulletin checks them too. The loans and deposits of
   Banregio as an individual bank have no external check.

| Total | Components that add up to it |
| --- | --- |
| `40100185` loans | `40100224` stages 1 and 2, `40100341` stage 3, `40100380` fair value |
| `40100085` traditional deposits | `40100079` demand, `40100080` time and issued debt, `40100084` dormant accounts |
| `40100013` net income | `40100180` continuing operations, `40100181` discontinued operations |

## Batches

| Batch | Mapping version | Valid from | Sums that hold | Bulletin dates |
| --- | --- | --- | --- | --- |
| Fiscal year 2026 | 1 | 2026-01-01 | 80 of 80 for each total | June 2026 |
| 2025 to 2026 | 2 | 2025-01-01 | 96 of 96 more for each total | June 2025, December 2025 |

Each batch is a new mapping version with an earlier start. The highest version that covers a day decides
(ADR 0008), so months that were already mapped keep the same meaning.

After a batch is published, no metric is publishable until `mbm calculate-metrics` runs. Run it before
`mbm publish-metrics`, as ADR 0015 requires and `Load CNBV history` does.

## Concepts left out

No other concept is active. The canonical concepts cover the individual bank only (`saldo` 130). The
consolidated figure (`saldo` 133) is stored but has no mapping.
