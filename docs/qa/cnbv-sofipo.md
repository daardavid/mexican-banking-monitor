# SOFIPO history and capital level (NICAP): how the values are checked

`mbm read-cnbv-sofipo --files DIR --output-dir DIR` reads two official CNBV sources that were already downloaded and
writes two CSV files. `mbm load-official-indicators` can store the same values (ADR 0024), and they are loaded in production.

| Source | Content | Months |
| --- | --- | --- |
| `SH_Sofipos.xlsm` | Balance and income of every company | January 2022 to December 2025 (it starts in 2006) |
| `ICAP_SOFIPOS_YYYYMM.pdf` | Net capital, capital requirement, NICAP, and early warning category | January 2022 to October 2026 |

## History

The values of every company are in the pivot cache of the workbook, not in its visible sheets. The reader keeps eight
concepts: total assets, liabilities, equity accounts, net income of the year, performing and past-due loans, loan loss
reserves, and traditional deposits.

- **Check of each company and month:** assets = liabilities + equity accounts + net income, within 1 peso.
- **Result:** it holds in 1,703 of 1,704 cases. In February 2024 company 027020 differs by 80 pesos and has no values.
- **Second source:** the total assets, loans, and deposits were compared with the quarterly SOFIPO bulletins from
  December 2023 on. For December 2024 to September 2025 the last bulletin of each date is equal for every company in
  both files. Earlier or later bulletins of the same date can differ, because CNBV corrects past months.

## NICAP

The capital level is the net capital divided by the requirement. The minimum for the best category is 131%.

- **Check of each row:** the printed NICAP must equal net capital / requirement within its own rounding. So the three
  numbers are of the same company. When the requirement is only a few pesos, the check is weak.
- **Check of the name:** the numbers belong to the code that is printed on the same line. The command reports each
  code whose printed name changes from one month to the next, because a crossed code would show there.
- **Lines that cannot be read:** a line with a company code that is not in its place is reported as `not_verified`.
- **Result:** 58 PDFs and 2,096 rows. 1,876 are verified, 153 have no value from CNBV, and 67 are not verified.
- **The 67 rows are all from January and February 2022.** Those files print two decimals (`217.00%`), but
  almost every value was rounded to a whole number, so the strict check fails. No value is kept for them.
- **Total row:** the sum of the companies is compared with the printed total. In many months they differ, because CNBV
  leaves some companies out of the total or includes some without a printed value. The difference is reported and
  does not reject the month.
- **Independent reading:** an audit read the 58 PDFs with another library. The code, name, and numbers are equal in the
  1,876 verified rows, and no company is missing.
- **Second source:** of 807 NICAP values that are also in the quarterly bulletins, 769 are equal. Of the 38
  differences, 35 are in bulletins published later than the date of the value, where CNBV can correct it. The other
  three are from bulletins of the same date (December 2024).

A CSV row says what CNBV printed that month. It is not updated when a later bulletin corrects it.

## Not done yet

- Storing the values. The current load is written for the CNBV portfolio file only (ADR 0022). SOFIPOs also need their
  own sector in the registry, which is a decision outside the current scope (banca múltiple).
- January 2026 on for the balance: the workbook ends in December 2025. The quarterly bulletins reach September 2026.
- Downloading the files automatically.
