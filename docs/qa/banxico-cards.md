# Banxico credit card comparison: how the PDFs are checked

`mbm read-banxico-cards --files DIR --output FILE.csv` reads six Banxico credit card comparison PDFs that were already
downloaded. Nothing is stored or published, and the command does not download files.

Source page: https://www.banxico.org.mx/tarjetascat/

## Groups

The title of each PDF names one of six groups. The filename, with or without accents and with an optional query suffix,
must name the same group.

| Group | Title |
| --- | --- |
| `classic_up_to_4500` | Clásicas y Básicas, credit limit up to 4,500 pesos |
| `classic_4501_to_8000` | Clásicas y Básicas, over 4,500 and up to 8,000 pesos |
| `classic_8001_to_15000` | Clásicas y Básicas, over 8,000 and up to 15,000 pesos |
| `classic_over_15000` | Clásicas y Básicas, over 15,000 pesos |
| `gold` | Oro |
| `platinum` | Platino |

## What the reader does

- It reads the table cells, not the text lines, so wrapped names and URLs are joined correctly.
  Names are joined with one space and URLs without a space. A table can continue on page 2.
- The data month comes from the title ("Datos a <mes> de <año>") and is written as the month end date.
- Fees and CAT are exact `Decimal` values. The printed card name is kept exactly, including source typos.
- Each row must have position, name, URL, a non-negative whole-peso fee, and a positive CAT with one decimal.
- Positions must be 1..n without gaps, CAT must be ascending (ties allowed), and card names must not repeat.
- The position, fee, and CAT of every table row must equal those of the text lines printed before
  "Notas relacionadas". Without that note the table may be cut, and the file is rejected.
- The folder must have all six groups once, and all files must have the same data month.
- Any error prints to stderr, exits with code 1, and writes no CSV.

The CSV has one row per card with `data_month`, `card_group`, `position`, `card_name`, `information_url`,
`annual_fee_mxn`, `advertised_cat_percent`, `source_file`, `source_sha256`, and `source_page`.

## Result with the official June 2026 files

| Group | Cards |
| --- | --- |
| `classic_up_to_4500` | 12 |
| `classic_4501_to_8000` | 17 |
| `classic_8001_to_15000` | 25 |
| `classic_over_15000` | 26 |
| `gold` | 30 |
| `platinum` | 32 |

All six files passed every check: 142 cards in total.

## Limits

- The advertised CAT is not the CAT of a particular person.
- Only products with more than 0.1% of the cards of their group are included.
- Figures are reported by the banks and are subject to review.
- The PDF does not print which bank issues each card, so no issuer column is added and none is guessed.
- There is only one source, so no second file confirms the values.
