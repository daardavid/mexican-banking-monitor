# ADR 0023: Minimum amount to show a ratio

- Status: Accepted as a default. The owner has not chosen the amount.
- Date: 2026-12-26

## Context

With every bank loaded, some ratios divide by almost nothing. A bank with a few pesos of deposits shows loans to
deposits of thousands of percent. The value is exact and says nothing about the bank.

## Decision

- The dashboard does not show a ratio when the amount it divides by is below **250 million pesos**. It shows
  "monto muy bajo para calcular" and keeps the amounts of the bank visible. An amount equal to the limit is shown.
- The amount that counts is:

  | Metric | Amount |
  | --- | --- |
  | `loans_to_deposits` | deposits of the month |
  | `delinquency_ratio` | stage 1, 2 and 3 loans of the month |
  | `loans_yoy_growth` | loans of twelve months before |
  | `deposits_yoy_growth` | deposits of twelve months before |
  | `return_on_assets` | average of the last twelve month-end balances of total assets |
  | `return_on_equity` | average of the last twelve month-end balances of equity |

- The rule is a versioned definition in `config/analytics.yml` (`minimum_amounts`). A new limit is a new
  `definition_version`; no code or data changes.
- It only acts when a value is displayed. Metrics are calculated, stored, and published as before. Anyone who reads
  the public table directly still sees every value.
- A hidden value does not enter the ranking, the percentile, or the alerts, and it does not count as missing data.
- If the definition cannot be read, the page says that the minimum was not applied. An input that the rule cannot
  read is an error, not a shown value.

**Who decided.** 250 million is a default proposed by the assistant that coordinates this work, from the measurement
below. It is not a decision of the owner, who can change it.

## Measured effect

Real CNBV data, January 2022 to September 2026, individual banks:

| Metric | Hidden | Total |
| --- | --- | --- |
| Loans to deposits | 322 | 2,658 |
| Delinquency ratio | 134 | 2,610 |
| Loan growth | 93 | 2,018 |
| Deposit growth | 286 | 2,065 |

- The largest loans to deposits ratio that remains is 13.6.
- With 100 million, 34 loans to deposits ratios above 2,000% remain. With 500 million, 60 more loans to deposits ratios and 117 more
  delinquency ratios are hidden.
- In September 2026 it hides: loans to deposits of KEB Hana and Bineo; delinquency of Intercam, Banco S3, and Bineo;
  loan growth of BIAfirme, Banco S3, Bineo, and Openbank; deposit growth of BIAfirme, Bank of China, KEB Hana, Bineo,
  and Hey Banco.
- High values above the limit stay visible, because they equal CNBV's: 24 delinquency ratios above 50% (Ualá and
  Intercam) and 7 deposit growths above 500% (Citi México and Openbank).
- Return on assets and return on equity: with 250 million nothing is hidden among the 1,644 values of each metric
  from January 2024 to September 2026, because the smallest averages are above the limit. With 500 million,
  Pagatodo would be hidden (17 ROA and 33 ROE values). The extreme values (Ualá ROE about -179% in November 2024,
  Bineo ROA about -31% in February 2025) are real losses and equal CNBV's own ratios, so they stay visible.
- The rule protects banks that start later. The 250 million value was chosen by the assistant, not by the owner.

## Rejected alternatives

- Not calculating or deleting the values: it loses exact, traceable data and cannot be undone by changing a number.
- A limit on the ratio itself: it would hide true problems.

## Consequences

Return on assets and return on equity use the same rule with `base_divisor: 12`, because they divide by the average of twelve month-end balances. Adding a minimum for another metric is a new entry in the same definition.
