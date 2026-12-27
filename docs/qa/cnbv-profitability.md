# CNBV profitability (ROA and ROE): evidence

- Date: 2026-12-26
- Environment: disposable local PostgreSQL. Nothing was loaded into production.
- Source file: the one described in `docs/qa/cnbv-all-banks.md`.

## Definition

- `return_on_assets` = net income of the last twelve months / average total assets (`40100001`).
- `return_on_equity` = net income of the last twelve months / average equity (`40100002`).

The average uses twelve month-end balances: the month itself and the eleven before it. CNBV publishes net income
(`40100013`) as a year-to-date figure. The income of one month is its figure minus the one of the month before;
January is already one month. Both metrics use the individual bank (`saldo` 130).

Net income is mapped from January 2023 on (`docs/qa/cnbv-historical-mappings.md`). A value needs the month and the
twelve before it, so the first one is January 2024.

The metric needs 25 facts of the same bank. The metric engine could already address earlier months (ADR 0018), so
there is no migration. The formula is told the calendar month, because January starts a new year-to-date figure.

## Checks

1. **The formula is CNBV's.** CNBV publishes in the same file the twelve-month net income (`40200015`), the ROA
   (`40200001`), and the ROE (`40200002`). Adding the monthly results gives the same twelve-month income in 5,888 of
   5,888 cases. CNBV's own twelve-month income over the average balance gives the same ROA and ROE in 5,896 of 5,896
   cases each. The whole formula, with its 25 inputs, can be calculated in 5,886 of them and is equal in all. The cases
   are every covered bank and the total, January 2022 to October 2026, with both `saldo` codes.
2. **The stored values are right.** The metric engine stored 1,644 values of each metric for January 2024 to September
   2026. All of them equal CNBV's ROA and ROE.
3. **Three published values are not calculated**, for each metric: Bineo in December 2024, Openbank in October 2025,
   and Hey Banco in January 2026. It is the twelfth month of each bank. CNBV gives a value then, and our metric also
   asks for the month before the first one (for Bineo that input would not change the result). From the thirteenth month on, no value is missing.
4. **Local load.** The file ran over databases that already held the 57 months of the three earlier concepts. No month
   was quarantined, no fact was pending, and the earlier facts did not change.

These checks prove the formula and the load. They do not prove CNBV's own figures, because all of them come from
the same file.

## Net income against the bulletin

`docs/qa/cnbv-all-banks.md` left some differences without explanation. In million pesos, `saldo` 133:

| Month | Bank | Series | Bulletin | What we found |
| --- | --- | --- | --- | --- |
| December 2022 | Banco del Bajío | 8,059.23 | 8,028.47 | Not explained |
| December 2022 | Multiva | 547.48 | 570.43 | Not explained |
| June 2023 | Ve por Más | 516.59 | 499.81 | Not explained. The July 2023 bulletin still prints the old figure |
| June 2023 | Bankaool | 36.53 | 52.42 | Not explained. The July 2023 bulletin still prints the old figure |
| December 2023 | Banco del Bajío | 11,012.60 | 11,091.41 | The bank first announced 11,091; a broker report of April 2025 shows 11,013 for 2023, like the series |

- The differences of the system total are exactly the sum of the differences of these banks.
- For December, the bulletin is the one of the next December, which prints the month again. For June 2023 it is the
  one of the month: the bulletin that would print it again (June 2024) is not on the site.
- We use the series, which holds the latest figure.

Sources for December 2023: elceo.com, "Ganancias de BanBajío crecen 37.4% en 2023", and the BX+ report on Banco del
Bajío for the first quarter of 2025.

## Rejected alternatives

- **Load `40200015`, the ready twelve-month income.** It is neither a balance nor a year-to-date flow, so it needs a
  new data nature and the change of a database constraint. It is also blank in the first eleven months of a bank.
- **Address the previous December.** It needs a migration and gives the same number.

## Limits

- A bank with little equity can show an extreme return: the ROE goes from -179% to 37%, and the ROA from -31% to 10%.
  The dashboard hides a bank whose twelve-month average is below 250 million pesos (ADR 0023); none is today.
- Net income of 2022 is still not used, so there is no return for 2022 and 2023.
- Each value publishes its 25 inputs. We estimate about 40 MB more in the public table for the whole history.
- The metrics are not in percentiles, rankings, drivers, or alerts.
