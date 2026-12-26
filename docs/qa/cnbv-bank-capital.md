# CNBV bank capital (ICAP): how the values are checked

`mbm read-cnbv-capital --files DIR --output FILE.csv` reads the monthly capital table of the banks from files that
were already downloaded. It writes a CSV. **Nothing is stored in the database or published yet.**

## Why the values need a check

CNBV publishes the table as a PDF. The order of the columns CCF, CCB, and ICAP changes from month to month, and the text
of a PDF has no cells, so a value could be read for the wrong bank or column. The same table is also in the monthly
bank bulletin (`BE_BM_YYYYMM.xlsx`, sheet `Art_121`), in real cells.

## What the reader does

- It takes the column order from the header of each file, never from a fixed position.
- Each printed name must be a known name of one bank of `config/institutions.yml`. An unknown or repeated bank, or a
  line that is not name + three numbers, is an error.
- CCF <= CCB <= ICAP must hold in every row.
- The month comes from the text of the table ("Cifras al ..."). For a PDF it must equal the month of the filename.
- When both files exist, every bank must be in both, with the same category and with values within 0.005 points (the
  PDF prints two decimals). One difference rejects the whole month.

Each row keeps the names, hashes, and positions of its files, and one of these states:

| State | Meaning |
| --- | --- |
| `verified_two_files` | The PDF and the bulletin agree on every bank |
| `single_file` | Only one file could be read. The row checks passed, but no second source confirms the values |

A month with a difference is a `conflict` and has no rows.

## Result with the official files

57 PDFs and 39 bulletins, January 2022 to October 2026:

- 32 months are confirmed by two files, with no difference in any bank.
- 23 months come from one file: 20 only from the PDF, and June 2024, May 2026, and August 2026 only from the bulletin.
- **January 2025, June 2026, and July 2026 have no value.** Their PDF is an image and no bulletin with that month was
  available.
- The PDF of June 2024 is not available on the official site (404).

## Not done yet

- Storing the values. The current load is written for the CNBV portfolio file only (ADR 0022), so capital needs its own
  source, concepts, and review.
- Reading image PDFs. A text recognition tool could misread a digit, and there is no second file to detect it.
- Downloading the files automatically.
