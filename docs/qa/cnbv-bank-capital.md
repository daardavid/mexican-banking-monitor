# CNBV bank capital (ICAP): how the values are checked

`mbm read-cnbv-capital --files DIR --output FILE.csv` reads the monthly capital table of the banks from files that
were already downloaded. It writes a CSV. `mbm load-official-indicators` can store the same values (ADR 0024); nothing is loaded in production.

## Why the values need a check

CNBV publishes the table as a PDF. The order of the columns CCF, CCB, and ICAP changes from month to month, and the text
of a PDF has no cells, so a value could be read for the wrong bank or column. The same table is also in the monthly
bank bulletin (`BE_BM_YYYYMM.xlsx`, sheet `Art_121`), in real cells.

## What the reader does

- It takes the column order from the header of each file, never from a fixed position.
- Each printed name must be a known name of one bank of `config/institutions.yml`. An unknown or repeated bank, or a
  line that is not name + three numbers, is an error.
- CCF <= CCB <= ICAP must hold in every row.
- The table must end with the total of the system. Without it, the table may be cut, and the file is rejected.
- In some months the PDF separates every letter. Then the reader joins the letters of each cell by position and applies
  the same checks.
- The month comes from the text of the table ("Cifras al ..."). For a PDF it must equal the month of
  the filename; a bulletin can hold the month before.
- When both files exist, every bank must be in both, with the same category and with values within 0.005 points (the
  PDF prints two decimals). One difference rejects the whole month.

Each row keeps the names, hashes, and positions of its files, and one of these states:

| State | Meaning |
| --- | --- |
| `verified_two_files` | The PDF and the bulletin agree on every bank |
| `single_file` | Only one file could be read. The row checks passed, but no second source confirms the values |

A month with a difference is a `conflict` and has no rows.
So is a month with several bulletins and no PDF; there is none today.

The bank printed as Finterra is now Banco Covalto. CNBV itself prints "Banco Covalto (antes: Finterra)".

## Result with the official files

57 PDFs and 38 bulletins, January 2022 to October 2026:

- 34 months are confirmed by two files, with no difference in any bank.
- 24 months come from one file: 23 only from the PDF, and June 2024 only from the bulletin, because its PDF is not
  available on the official site (404).
- No month is missing. An audit read the 57 PDFs again with another library and found no crossed value.
- January 2025 has a note from CNBV: it lowered the ICAP of Bankaool from 14.05% to 8.79%. The table has the lower value.

## Not done yet

- Storing the values. The current load is written for the CNBV portfolio file only (ADR 0022), so capital needs its own
  source, concepts, and review.
- Downloading the files automatically.
