# Every bank in the CNBV window: evidence

- Date: 2026-12-26
- Environment: disposable local PostgreSQL. Nothing was loaded into production.
- Source file: the one described in `docs/qa/cnbv-backfill-pilot.md` (months `200012` to `202610`, ZIP SHA-256
  `58af36eb…`), downloaded again on 2026-12-26 without changes.

## Which banks

The catalog has 83 codes: the system total, six group aggregates, and 76 banks. 56 banks have figures since
January 2022 and are in `config/institutions.yml`. The other 20 ended earlier and are left out, because the
load starts in January 2022.

| Code | Bank | First month | Last month |
| --- | --- | --- | --- |
| `040103` | American Express | before 2022 | June 2023 |
| `040143` | CIBanco | before 2022 | August 2025 |
| `040165` | Banco Bineo | January 2024 | - |
| `040169` | Openbank | November 2024 | - |
| `040167` | Hey Banco | February 2025 | - |
| `040170` | Revolut Bank | November 2025 | - |
| `040171` | Banco Plata | March 2026 | - |
| `040638` | Nubank | August 2026 | - |

The first month is the first one with a figure other than zero in loans, deposits, or net income. It is not a
licensing date. The source gives no reason for an ending.

**One gap.** Citi México (`040124`) has net income but no loans or deposits row from January to July 2022. It is
the only bank with part of a month missing.

## Checks

1. **System total.** For loans, deposits, net income, stages 1 and 2, stage 3, and fair value, the published total
   equals the sum of the banks, with no difference, in every month since January 2022 and both `saldo` codes
   (696 totals). No bank with figures is left out.
2. **Bulletin.** `saldo` 133 against ten monthly bulletins, in million pesos. Equal means a difference below
   0.001. The counts include the system total.

| Bulletin | Loans | Traditional deposits | Net income |
| --- | --- | --- | --- |
| December 2022 | 49 of 51 | 51 of 51 | 31 of 51 |
| June 2023 | 51 of 51 | 51 of 51 | 48 of 51 |
| December 2023 | 48 of 50 | 47 of 50 | 41 of 50 |
| December 2024 | 50 of 52 | 50 of 52 | 40 of 52 |
| June 2025 | 53 of 53 | 53 of 53 | 53 of 53 |
| August 2025 | 53 of 53 | 53 of 53 | 53 of 53 |
| December 2025 | 49 of 52 | 51 of 53 | 40 of 52 |
| June 2026 | 54 of 54 | 52 of 54 | 51 of 54 |
| September 2026 | 55 of 55 | 55 of 55 | 55 of 55 |
| October 2026 | 55 of 55 | 55 of 55 | 55 of 55 |

The December 2025 bulletin has no comparable row for Intercam Banco in loans and net income.

**Why older months differ.** Each bulletin also prints the same month of the year before, for loans and net
income. That later column agrees with the series:

| Month | Printed again in | Loans | Net income |
| --- | --- | --- | --- |
| December 2022 | December 2023 | 51 of 51 | 48 of 51 |
| December 2023 | December 2024 | 50 of 50 | 48 of 50 |
| December 2024 | December 2025 | 52 of 52 | 52 of 52 |
| June 2025 | June 2026 | 53 of 53 | 53 of 53 |

So CNBV restates the December figures after its first bulletin, mostly net income, and the series holds the
restated ones. June 2023 has no later column here: its net income differs for Ve por Más, Bankaool, and the total. Net income still differs for Banco del Bajío and Multiva in December 2022 and for Banco del Bajío
in December 2023, and with them the total. We do not know why. The differences of December 2025 and June 2026
have no later bulletin yet.

Four banks changed their name under the same code: ABC Capital is Ualá (`040138`), Autofin is Kapital
(`040128`), Forjadores is Banfeliz (`040149`), and Deutsche Bank, later CBM Banco, is Citi México (`040124`).

## Local load

The official file was loaded with the project's own code into an empty local database, January 2022 to
September 2026:

- 57 months, all `ready`. 17,678 facts, the exact number expected, all accepted. No unregistered bank.
- Every fact equals the source row, compared with a separate reader. No other figure than zero was left out.
- 12,515 metric values, the same number published. Each one was calculated again from the source file and agrees.
- Missing inputs: 7 months of each ratio and share for Citi México. Each growth metric misses 63 values: those
  same months one year later, and 56 in the first year of the six new banks. Growth starts in January 2023,
  because 2022 has no base year. A ratio with a zero divisor is not calculated: 229 months of
  `loans_to_deposits`, 213 of loan growth, 166 of deposit growth.
- 711 review warnings, which do not block: 701 large monthly changes, mostly in small or new banks, and 10
  net income figures whose January does not look like a new year.

## Load over the four banks

An independent audit loaded the 57 months with the previous code and the four banks, which gave the production
counts (1,710 facts and 1,044 metric values), and then ran this version over them. It added the other banks in
every month, kept the 1,044 values, replaced no fact, and a second run skipped the 57 months.

## Limits

- **Extreme ratios.** Some banks have almost no deposits or loans in the divisor month, and the arithmetic then
  gives correct but useless values. The source prints 1 peso of deposits for Intercam Banco in January 2026, so its
  `loans_to_deposits` is 837,034,445. 160 of the 12,515 values are above 2,000%. A minimum divisor is a
  methodology decision that nobody has made yet. **Decide it before these values reach production.**

- The individual figures (`saldo` 130), which the metrics use, have no bulletin to compare with. Only the
  system total checks them.
- The bulletin check covers ten months, not all of them.
