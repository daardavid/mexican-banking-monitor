# CNBV backfill pilot: reconciliation evidence

- Date: 2026-12-26
- Environment: disposable local PostgreSQL. Nothing was loaded into production.
- Source file: CNBV member `sh_datos_40.csv` generated on 2026-11-27, months `200012` to `202610`.
  ZIP SHA-256 `58af36ebb48506a94c5355508a947f56dca890c682831a504e2df55a988ce2eb`.

## Load

| Window | Months | Facts | Quarantined | Pending |
| --- | --- | --- | --- | --- |
| 2025-06 to 2026-06 (pilot) | 13 | 312 | 0 | 0 |
| 2022-01 to 2026-10 (probe) | 58 | 1,392 | 0 | 24 |

The probe skipped the 13 pilot months and added the other 45. The 24 pending facts are October 2026, the
newest month, which the policy does not accept on its own (ADR 0012). A later file does not release them:
each one needs a person, so the production load refuses the newest month.

Two earlier attempts failed before any month was read: CNBV had changed its certificate chain and the row
layout of the file. ADR 0010 and ADR 0011 record both changes. No attempt left a fact behind.

## Reconciliation with the CNBV bulletin

The monthly bulletin `BE BM` is a separate CNBV publication, consolidated with each bank's SOFOM E.R.
The check covers BBVA México, Banorte, Banco Azteca, and Banregio in December 2022, December 2024,
June 2025, December 2025, and June 2026, in million pesos.

| Concept | Bulletin table | Result for `saldo` 133 |
| --- | --- | --- |
| `40100185` loans | `Pm2`, Cartera total | 18 of 20 equal |
| `40100085` traditional deposits | `EF Resumen`, Captación tradicional | 20 of 20 equal |
| `40100013` net income | `Pm2`, Resultado neto | 18 of 20 equal |

Equal means a difference below 0.001 million pesos. The four differences are Banregio in December 2022 and
December 2024. CNBV restated both: the bulletins of December 2023 and December 2025 print the prior-year
values that the historical file holds.

`saldo` 130 differs from the bulletin mainly for Banregio, which consolidates Start Banregio, and slightly
for BBVA México in December 2022. This agrees with the meaning of `130` and `133` in ADR 0012.

## Limits

- Five dates were compared, not every month.
- The bulletin does not publish the individual figures of `130`, so that scope has no external check
  except for banks where both scopes are equal.
