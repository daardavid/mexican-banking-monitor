# ADR 0028: Official documents on other hosts, and two wording rules

- Status: Proposed
- Date: 2026-12-29
- Amends: ADR 0026

## Context

Openbank, BBVA, and Kubo publish their rate and GAT in official documents that the rules of
ADR 0026 could not read. Openbank's leaflet is served from its group's asset host. Kubo's page
has no rates in its HTML: one of its scripts names a JSON file on another host. BBVA writes
amounts as `$2 mil a $49 mil`, and Kubo names terms `3 meses` and `1 año`.

## Decision

1. An institution may declare `official_asset_domains`. They are accepted only for a PDF or JSON
   document reached from a page on an official domain, and for its redirects. They are never
   accepted for the source page, the link shown to savers, or a cross-check page.
2. A product may declare `script_document: {url, script_pattern}`. On every reading the official
   page must include exactly one script matching the pattern, that script must contain the exact
   document address, and only then is the document read. Any failure hides the product, and an
   outage never reuses an earlier value. The script is never stored or printed.
3. `N mil` counts as N x 1000 in the literal-number check, and `mil millones` does not. BBVA's
   products use `49000` as their maximum: the document does not say what applies between
   $49,000 and $50,000, so no `49,999.99` is assumed.
4. In the literal-number check, `3 meses` stands for exactly 90 days and `1 año` for exactly
   365 days. No other month or year label gains a meaning.
5. A configured `cross_check` must agree with the rate even when the primary source publishes a
   GAT. Openbank's promotional rate publishes only while its product page still states the
   monthly purchase condition.
6. Validity dates may be written `02 de Febrero del 2027`.

## Consequences and limits

- A live read on 2026-12-29 from a home connection published 34 of 47 products. GitHub runners
  have not been tried against these three sites.
- BBVA: swapped or missing headers and cells hide the product, but values swapped under
  unchanged headers could still pass the GAT check, because close terms give the same GAT.
- Kubo: the page is not executed, so the evidence that it shows this file is that its script
  names it. The file does not say "tasa fija" or "antes de impuestos"; the conditions keep the
  reviewed wording. A new file name hides Kubo until `url` is reviewed.
- Openbank: the asset host serves other companies of the group, so the link must come from the
  product page and match the configured file name.
