# CNBV historical mappings: evidence per batch

A mapping may cover an earlier year only when the CNBV line means the same thing in that year. Three
checks support each batch. All use the source file described in `docs/qa/cnbv-backfill-pilot.md`.

## Checks

1. **Accounting regime.** The notes of the CNBV monthly bulletin say that the current accounting criteria
   apply from 1 January 2022. The notes from December 2022 to June 2026 carry the same paragraph and name no
   later change for these lines. They also do not mention the option for 2022 described below, so their
   silence alone proves nothing. Footnote 1 of the sheet `Portadilla II` also defines total loans since January 2022 as stages
   1, 2, and 3 plus fair value, with the same words in all six bulletins from December 2022 to June 2026.
2. **Arithmetic integrity.** Every total equals the sum of the same published components, with no difference, for
   the four target banks, both `saldo` codes, and every month of the batch. This
   finds a broken or partial series, but it does not prove comparability: the sums also hold in 2021, before
   the criteria changed.
3. **Bulletin.** The consolidated values (`saldo` 133) equal the official bulletin on the compared dates. The
   mappings use the individual bank (`saldo` 130). For BBVA México, Banorte, and Banco Azteca both figures are
   equal in every month since January 2025, so the bulletin checks them too. From 2022 to 2024 this holds for
   Banorte and Banco Azteca. BBVA México differs slightly in net income and in some months of deposits. The
   individual figures of Banregio have no external check in any year.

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
| 2022 to 2024, loans and deposits | 3 | 2022-01-01 | 288 of 288 more for each total | December 2022, December 2023, December 2024 |
| 2023 to 2024, net income | 3 | 2023-01-01 | 192 of 192 more | December 2023, December 2024 |

Each batch is a new mapping version with an earlier start. The highest version that covers a day decides
(ADR 0008), so months that were already mapped keep the same meaning.

After a batch is published, no metric is publishable until `mbm calculate-metrics` runs. Run it before
`mbm publish-metrics`, as ADR 0015 requires and `Load CNBV history` does.

## Net income of 2022 is left out

A resolution published in the Official Gazette on 23 September 2021 let banks keep the contractual interest
rate during 2022 and move to the effective interest rate in 2023. BBVA México used that option: its audited
statements for 2022 (notes 3 and 40) describe a prospective change on 1 January 2023 and say that the initial
effect was impracticable to calculate. Banorte describes the effective rate from January 2022. So the 2022
figures of two banks can follow different methods, and they are not `EXACT`.

The facts of 2022 are stored, but they have no mapping for net income. Using them needs a decision about their
comparability class. Total loans are not affected in the same way, because CNBV reports deferred items on a
separate line (`40100576`); this is our reading, not a statement of CNBV.

Sources: <https://dof.gob.mx/nota_detalle.php?codigo=5630656&fecha=23/09/2021> and the 2022 audited
statements of BBVA México on its investor site.

## Quality report per year

`mbm backfill-report` over the local load of the real file:

| Year | Ready months | Facts | Warnings |
| --- | --- | --- | --- |
| 2022 | 12 of 12 | 288 | 0 |
| 2023 | 12 of 12 | 288 | 0 |
| 2024 | 12 of 12 | 288 | 0 |
| 2025 | 12 of 12 | 288 | 0 |

`large_change` compares balances only, and January 2022 has no earlier month in the window, so this table does
not test the first month. Loans of Banco Azteca rose 8.7% in January 2022, and we do not know why.

In December 2022 and December 2024, Banregio's loans and net income differ from the bulletin of the same
month, because CNBV restated them later. The restated values match (see `docs/qa/cnbv-backfill-pilot.md`).
The monitor holds the values that CNBV publishes today, not the ones first printed in 2022 or 2024.

## Before January 2022

The mappings stop there on purpose. The accounting criteria changed on that date, and the notes
of the CNBV series say that it is not comparable across it (ADR 0011). An earlier start needs its own review and probably another
comparability class.

## Concepts left out

No other concept is active. The canonical concepts cover the individual bank only (`saldo` 130). The
consolidated figure (`saldo` 133) is stored but has no mapping.
