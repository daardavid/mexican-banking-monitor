# CNBV delinquency ratio (IMOR): evidence

- Date: 2026-12-26
- Environment: disposable local PostgreSQL. Nothing was loaded into production.
- Source file: the one described in `docs/qa/cnbv-all-banks.md`.

## Definition

`delinquency_ratio` = stage 3 loans (`40100341`) / (stage 1 and 2 loans (`40100224`) + stage 3 loans).
Loans at fair value (`40100380`) are outside both terms. The metric uses the individual bank (`saldo` 130).

It starts in January 2022, when the accounting criteria that define the stages began. Earlier months used
past-due loans, a different concept, and are not mapped.

## Checks

1. **The formula is CNBV's.** CNBV publishes its own IMOR in the same file (`40200017`). From January 2022 to
   October 2026, for every covered bank, the total, and both `saldo` codes, the formula equals the published
   value in 5,436 of 5,436 cases, at the five decimals that CNBV prints. Neither side has a value that the
   other lacks.
2. **The stored values are right.** The 2,610 values that the metric engine stored for January 2022 to
   September 2026 equal CNBV's IMOR, all of them. No published IMOR of a covered bank is missing.
3. **Components.** Stages 1 and 2, stage 3, and fair value add up to total loans, and the published total equals
   the sum of the banks. See `docs/qa/cnbv-historical-mappings.md` and `docs/qa/cnbv-all-banks.md`.

4. **Bulletin.** The sheet `Portadilla II` of the monthly bulletin states the same formula since January 2022.
   Its sheet `CCT` prints the IMOR of each bank for `saldo` 133. Equal means a difference below 0.001 percentage
   points. The counts include the system total. Banks without an IMOR in the bulletin, or without stage 3 loans,
   are not compared.

| Bulletin | Equal | Differences (series, bulletin) |
| --- | --- | --- |
| December 2022 | 35 of 38 | BBVA México 1.578, 1.573; Banregio 1.320, 1.283; total 2.088, 2.086 |
| June 2023 | 39 of 39 | - |
| December 2023 | 38 of 38 | - |
| December 2024 | 40 of 40 | - |
| June 2025 | 41 of 41 | - |
| August 2025 | 41 of 41 | - |
| December 2025 | 37 of 39 | Bancoppel 4.506, 4.446; total 2.177, 2.169 |
| June 2026 | 44 of 44 | - |
| September 2026 | 45 of 45 | - |
| October 2026 | 45 of 45 | - |

The differences are only in December, the month that CNBV restates after its first bulletin
(`docs/qa/cnbv-all-banks.md`). We did not check them against a later bulletin. The December 2025 bulletin has no
December row for Intercam Banco.

CNBV's IMOR and the two inputs come from the same file, so check 1 proves the formula and not the balances. The
individual figures (`saldo` 130), which the metric uses, have no bulletin to compare with.

## Local load over existing data

The official file ran with this version over databases that already held the 57 months of the three
earlier concepts for every bank. The window was split in four, one copy of the database each:

- 57 months succeeded and none was quarantined. 11,776 new facts, all accepted; the 17,678 earlier facts did
  not change.
- 2,610 values. 277 bank-months have no loans in any stage, so the ratio is not calculated. Citi México has no
  loan rows for 7 months (January to July 2022), as in the other metrics.

## Limits

- Banks with few loans show extreme but correct values: 27 of the 2,610 are above 50%. The dashboard
  hides those that divide by less than 250 million pesos (ADR 0023).
- The ratio does not include write-offs. A bank that writes off its bad loans shows a lower IMOR. CNBV also
  publishes an adjusted ratio, which this metric is not.
- The metric is not in percentiles, rankings, drivers, or alerts. Adding it there needs new versions of those
  definitions.
