# ADR 0026: Automatic publication of advertised savings rates

- Status: Proposed
- Date: 2026-12-27
- Amended by: ADR 0028 (document domains, script-named documents, amounts and terms,
  cross-check, and the Openbank, BBVA, and Kubo statements below)

## Context

Savers need current advertised deposit rates, but the site must not show a false rate. A person
cannot review every rate every week. Rules alone therefore decide whether a rate is published,
held, or hidden. Hiding a good rate is acceptable; publishing a false rate is the worst failure.
The configuration is versioned YAML, and no advertised rate value is stored in it: the rate,
GAT nominal, and GAT real are always extracted from the official page.

Official pages commonly publish the rate, the GAT, and the lasting conditions in separate
passages. Requiring one passage of at most 600 characters to hold everything left most products
`link_only`. The evidence model therefore separates those bounded passages without weakening the
rule that every value and condition must come from the official document.

## Decision

- `config/savings_rates.yml` is the strict editorial contract (`extra=forbid`, validated by
  `mbm validate-config` as well). It declares institutions (name, kind `banco` or `sofipo`,
  official https domains, public URL, optional `link_only` with reason) and products (stable id,
  Spanish name, `term_days` or null for on-demand, Spanish conditions sentence, exact decimal
  minimum and maximum amounts, `rate_kind`, `compounding`, official source URL, format
  `html`/`pdf`/`json`, bounded evidence, required `context_fingerprints` for every readable
  product, optional `cross_check`, optional `valid_until_pattern`, optional
  `expected_warnings`, and optional `guard_until`). Nu is `link_only` because its site rejects
  automated reading. Products without patterns are `link_only` and must not declare
  `context_fingerprints`.
- Product evidence is the combination of:
  - `pattern`: a bounded regex over the normalized page text that must contain the named group
    `rate`, anchored to the product or tier label and/or the term header. It may also contain
    `gat_nominal`/`gat_real` when the same bounded passage publishes the GAT. Gaps between
    matched parts are the literal page text, with bounded wildcards only for dates or numbers
    that may legitimately vary; arbitrary `.{0,N}` gaps are not allowed.
  - optional `gat_pattern`: a separate bounded regex with `gat_nominal` and `gat_real`, anchored
    to the same product/tier and term. The GAT rule links the rate passage and the GAT passage.
    A GAT nominal and GAT real table far apart may be matched as two bounded matches of the same
    `gat_pattern` only when each match carries one named group, each is anchored to the same
    tier row and term, and each is at most 600 characters; two different values for either
    group are ambiguous and hidden.
  - `requires`: a list of bounded regexes that must each be present on the same document:
    product title, on-demand wording or term, condition, and minimum/maximum. Every matched
    passage is at most 600 characters.
  - `pattern`, `gat_pattern`, each `requires` passage, and `valid_until` are quoted in the state
    (schema version 3, `quotes` list). The primary `quote` remains the rate passage.
  - `context_fingerprints` maps every evidence passage (`pattern`, `gat_pattern`, every
    `requires` entry by position, `cross_check`, and `valid_until`) to the SHA-256 of the
    skeleton of the visible text from 300 skeleton characters before to 300 skeleton characters
    after the match, using the same `guard_until` cut as the warning guard and cutting outer
    edges at word boundaries. The skeleton is `normalize_text`, casefold, every number (digits
    with separators) replaced by `#`, every month name or abbreviation next to a number or
    `de`/`del` replaced by `M`, and spaces collapsed. The window is built from the skeleton of
    the page rather than raw character offsets, so a longer or shorter number or a different
    month name does not shift the text. When one passage regex matches more than once, its
    fingerprint hashes the ordered skeleton windows of every match. A missing fingerprint for a
    declared passage is a configuration validation error; a missing or different fingerprint
    at run time hides the product with `context_changed`. This structural guard runs before the
    word guard: any new or changed words near a rate hide it, whatever they say and including
    text that would otherwise be an `expected_warnings` exception, while changed numbers or
    dates still pass to the other rules. A harmless rewording therefore hides the rate until
    the maintainer reviews the new skeleton text and updates the fingerprints in a reviewed
    pull request.
- The normalized text of a page is NFC, collapsed whitespace, and no script/style code.
  Hidden or struck-out HTML is not visible text: subtrees with `hidden`, `aria-hidden="true"`,
  inline `display:none`/`visibility:hidden`, `<del>`, `<s>`, `<strike>`, `<template>`, and
  `<noscript>` are skipped, with void HTML tags handled without swallowing later content.
  HTML is parsed with `HTMLParser` for both visible text and Next.js data so script-heavy pages
  stay linear. For HTML pages served by Next.js, string values serialized in a visible
  `<script id="__NEXT_DATA__" type="application/json">` are also included because the official
  Uala FAQ carries its maximum amount there; ordinary script/style content is still excluded.
  If a real saved page keeps needed legal text inside a skipped block, the product becomes
  hidden instead of making an exception.
- Pure functions in `src/mx_bank_monitor/domain/savings_rates.py` evaluate every rule with a
  stable reason code:
  - `official_domain`: https and the final host after redirects inside the institution's
    official domains.
  - `quote_found`: one distinct match for `pattern`, one distinct GAT passage pair for
    `gat_pattern`, and every `requires` passage present; two or more different values are
    ambiguous and hidden. `discover_link` must also resolve to exactly one distinct official
    https link matching its pattern; zero or 2+ hides with `quote_found`.
  - `in_force`: a validity date on the page or leaflet is not past; a page that states none is
    allowed and recorded as absent. Validity text present on a product page is captured with
    `valid_until_pattern`.
  - `warning_text`: the word guard is a second layer over the visible text from 300 characters
    before to 300 characters after every matched passage. It hides the product when it finds:
    - an end date in the past or without a year: any `hasta <date>` with or without
      `vigente`/`vigencia`/`válido`, a direct `vigencia`/`vigente al`/`válido` date, or the end
      of a range `vigente`/`válida del X al Y` (with partial range starts resolved against the
      end). Two-digit years, abbreviated months, and month-only dates are read; a month-only end
      date is the last day of that month.
    - any date range `del <date> al <date>` even without `vigente`/`válido`, using the same
      coverage test as a validity range (start after the reading date, end before it, or a date
      without a year).
    - a start date in the future or without a year: `inicia`, `a partir de`, `desde`, and
      `vigente`/`válido`/`vigencia del` date or range. A month-only start date is the first day of
      that month.
    - word stems `termin-`, `finaliz-`, `conclu-`, `expir-`, `venci-` (excluding the ordinary
      legal `vencimiento`), `cancelad-`, `descontinuad-`, `suspendid-` (including `suspendimos`),
      `agotad-`, `caducad-`, and `retirad-`; `ya no se ofrece`, `ya no está disponible`,
      `ya no aplica`, `no vigente`, `fuera de vigencia`, `deja`/`dejó`/`dejamos de`,
      `por primera vez`, `próximamente`, `solo por hoy`, and `hasta agotar`; new-customer and
      first-time wording (`nuevos`/`nuevas` usuarios/clientes/cuentas, `nuevo ingreso`,
      `primera inversión`, `primera contratación`, `primer mes`, `primeros N` or a
      written-number días/meses, `N primeros meses`, and `por N meses`); `fin de <mes>`;
      `bienvenida`; or `por tiempo limitado`. Ordinary legal text such as `al vencimiento` and
      `por 30 días` is not a warning. `no disponible` hides only when `producto`, `tasa`,
      `oferta`, or `promoción` appears in the same sentence.
    A product may list an exact warning literal in `expected_warnings` only when its
    `conditions` tell the saver about it; this skips only the word guard and never the
    structural fingerprint check. `guard_until` bounds both the word window and the fingerprint
    window at a configured literal without rates or percentages: either a next-product label or
    the trailing text of the previous promotional paragraph when a neighbouring product's note
    would otherwise hide a good rate on a real saved page. The guard does not see a warning
    farther than 300 characters from a matched passage or on another page (other than the
    configured `cross_check` page, whose own evidence passage is fingerprinted).
  - `gat_matches`: when GAT nominal is published, compare with
    `GAT = ((1 + rate*d/360)^(360/d) - 1)` using exact `Decimal`, where `d` is compounding days
    (`daily` 1, `weekly` 7, `monthly` 30, `at_term` `term_days`), tolerance 0.005 percentage
    points (the rounding of a GAT published to two decimals), so a one-cent change in the rate
    does not sneak inside rounding tolerance. When both GAT nominal and real exist, implied
    inflation `(1 + gat_nominal)/(1 + gat_real) - 1` must be between 2% and 8%.
  - `confirmed_by_second_method`: when the page publishes no GAT, a `cross_check` in a
    different passage or page of the official site must give the same rate; no `cross_check`
    hides the product.
  - `two_readings`: two separate downloads in the same run give the same extracted values and
    the same discovered link. One page is downloaded once per pass even when several products
    use it or when it is discovered from a product page.
  - `plausible`: `0 < rate <= 20`.
  - `large_change`: against the last published value, a change over 1 percentage point or over
    20% of the value is held until a later Mexico City calendar day reads the same new value.
  - `freshness`: the published rate expires at
    `min(validity date, last good reading + 10 days)`. An unreachable or blocked page reuses the
    previous value only while the previous result was published and not expired. Any hidden or
    held result marks the value withdrawn, so a later outage cannot bring it back;
    `last_published` remains only as the `large_change` baseline. A rate that cannot be read
    again disappears on its expiry date; a failed rule outside `unreachable`/`blocked` hides it
    immediately.
- Policy for compounding: the declared convention must be what the page says or the convention
  that makes the published GAT agree within the rounding tolerance. Where the page does not
  state a convention and the published GAT selects one, the YAML carries the comment
  `compounding inferred from the published GAT`. Such a convention is not verified by the page
  wording on the first read; the GAT rule guards later changes against it. For example,
  Compartamos and Plata use `monthly` inferred from the published GAT, while Finsus and
  Kapital 360 use `at_term` inferred from the published GAT. When the page states a convention
  that also matches the published GAT, that stated convention is kept.
- Config checks:
  - Every number in readable product `conditions`, `min_amount`, `max_amount`, and `term_days`
    must appear as a literal number in `pattern`, `gat_pattern`, or `requires`. Normalization
    removes `$` and thousands commas (`$10,000` equals `10000`) and accepts `un año` or
    `12 meses` for 360/365-day terms. An exclusive lower bound such as "saldo que excede
    $10,000" may be stored as `10000.01` while the literal threshold `10,000` is still required
    in the evidence. Link-only products have no evidence patterns and are exempt from the
    literal check, but their conditions must still be clean.
  - Every readable product must declare `context_fingerprints` with a 64-character lowercase
    hexadecimal SHA-256 for `pattern`, exactly when present for `gat_pattern`, `cross_check`,
    and `valid_until`, and one entry per `requires` passage. A missing or unexpected
    fingerprint is a validation error; link-only products without patterns must not declare
    any.
  - `conditions` contains only lasting conditions in Spanish; dates (calculation dates, leaflet
    validity dates, "la página oficial mantiene...", etc.) are rejected by validation.
  - `guard_until` and every `expected_warnings` literal must not contain a percentage (`%` or
    `por ciento`); no live advertised rate may be stored in YAML.
- The URL must be the document that really has the text. On pages such as Stori, BBVA, and
  Revolut, the product page is HTML and the leaflet is a linked PDF. Optional
  `discover_link: {pattern}` inspects href attributes on the product page, resolves them against
  the page URL, keeps only https links inside the institution's official domains, and requires
  exactly one distinct link whose resolved URL matches the pattern. That document is read in
  both passes; its format is inferred from the path extension (`.pdf`, `.json`, otherwise
  HTML). Zero or 2+ matching official links hide the product with `quote_found`. The saved-pages
  map maps the real document URL to its copy, while the CSV/official URL shown to users stays
  the public product page. If the saved evidence does not show where the document lives, the
  HTML page is used if it has rate and GAT; otherwise the product stays `link_only` with reason
  `address of the document not found`. No address is invented.
- Reader reason codes are also stable: `link_only`, `unreachable`, `blocked`,
  `robots_disallowed`, `redirect_outside_official_domain`, `redirect_loop`, `too_large`,
  `invalid_content`, `http_error`, and `previous_state_unreadable`.
- The reader in `src/mx_bank_monitor/ingestion/savings_rates.py` uses httpx with a generic
  User-Agent, respects `robots.txt` with `urllib.robotparser` (401/403/5xx or unreachable robots
  means do not read; 404 is allowed), pauses between requests to the same host, has timeouts and
  a size limit, follows redirects only inside official domains checking every hop, and treats
  401/403/429 or a challenge page as `blocked` with no retry and no alternate route. PDF text
  uses the repository's `pdfplumber` dependency; json uses the normalized raw JSON text. A
  `--saved-pages` JSON map allows offline tests and local runs.
- `mbm savings-rates-context [--saved-pages map.json] [--config-dir config]` reads the
  configured pages, prints the current fingerprint and skeleton text of every evidence passage
  for review, and never writes `config/savings_rates.yml`. It works from saved copies or the
  polite live reader and can print fingerprints for a newly added pattern before they are
  committed. The maintainer copies reviewed fingerprints into the YAML in a reviewed pull
  request.
- `mbm read-savings-rates --output rates.json --state state.json [--previous-state state.json]
  [--saved-pages map.json]` writes `rates.json` with exactly the site contract:
  `{"generado":"YYYY-MM-DD","tasas":[...],"solo_enlace":[...]}`. Each `tasas` entry has exactly
  `id`, `institucion`, `tipo`, `producto`, `tasa_anual_pct`, `tipo_tasa`, `plazo_dias`,
  `condiciones`, `monto_minimo_mxn`, `monto_maximo_mxn`, `gat_nominal_pct`, `url`, `leida_el`,
  `vence_el`, and `cita`; decimals are strings, `plazo_dias` is an integer or null, and `url` is
  the product's public page. Each `solo_enlace` entry has exactly `institucion`, `producto`,
  `url`, and `motivo`. `gat_real` is read for the inflation sanity check but is never written to
  `rates.json`; technical detail (quotes, hashes, GAT real, state) stays in `state.json`.
- State schema is version 3: per product it stores `last_published` (the `large_change`
  baseline), `pending_change`, `withdrawn`, and `needs_confirmation`. `parse_previous_state`
  treats a state as unreadable unless every rate is `0 < rate <= 20`, every reading date is not
  in the future, and expiry is at most reading date + 10 days. A corrupt or missing
  `--previous-state` file never publishes: readable values are kept as `pending_change` (held
  with `previous_state_unreadable`) and published only when a reading on a later Mexico City day
  confirms the same value. When the previous state is unreadable and the site is also down, the
  product stores `needs_confirmation`, so the first value read later is held as a pending change
  until another Mexico City day confirms it. An absent `--previous-state` option is a true first
  run and may publish.
- `.github/workflows/read-savings-rates.yml` runs daily and by `workflow_dispatch`, with
  top-level `contents: read` and `actions: read`. Its `read` job uses no secrets, pinned
  actions, the newest `savings-rates` artifact of `main` fetched
  and the built-in token, exports public `tasas.json` without `cita` with
  `mbm export-public-rates`, writes `reading.json` plus a drop report, and uploads
  `rates.json`, `state.json`, `tasas.json`, `reading.json`, `drops.json`, and `drops.md` with
  90-day retention. No successful run is a true first run; when a previous run exists but its
  artifact cannot be downloaded or has no `state.json`, the job fails instead of treating it
  as a first run. It reads public pages only. A separate `publish` job runs only from `main`
  in a non-fork repository with job-level `contents: write` and no secrets, runs
  `mbm check-public-data` through `scripts/publish_public_data.sh`, and publishes `tasas.json`
  to the orphan `datos` branch without force (ADR 0027, `docs/operations/public-data.md`).
  A separate `report-drops` job also needs only `read`, runs only from `main` in a non-fork
  repository, and has job-level `issues: write` plus `contents: read`. It keeps one open
  issue for products that were published and are not published now, editing that issue in
  place until they publish again.

## Limits

- The rules cannot detect an institution publishing a wrong rate consistently across all of
  its official pages, with a matching GAT and cross-check and identical readings. They detect
  inconsistencies, drift, impossible GAT, expired dates, warning text, sudden changes,
  unreachable or blocked pages, ambiguous or missing passages, and changed required numbers or
  condition passages.
- For a product without GAT, changing both the rate and its `cross_check` consistently in the
  same run is the honest limit: two independent passages that agree on a new value look like a
  legitimate new rate. The mutation script counts this case separately from wrong publications.
- An isolated changed GAT real value whose implied inflation still lies between 2% and 8% cannot
  be distinguished from a correct one using the page alone; the rule checks the published
  nominal identity and the inflation sanity range, not an external inflation figure. GAT real is
  never written to `rates.json`, so such a mutation does not publish a false rate or GAT nominal.
- The matched passage limit is 600 characters for every evidence regex. When the product name,
  term, condition, and rate cannot be assembled from bounded passages on the official document,
  the product stays `link_only` instead of using a weak pattern.
- The structural guard is deliberately fail-closed: a harmless rewording near a rate hides the
  product with `context_changed` until the maintainer reviews the skeleton text and updates the
  fingerprint in a reviewed pull request. An `expected_warnings` literal only skips the word
  guard; it cannot skip a changed fingerprint.
- The context guard and the word guard only see the 300-character skeleton window around each
  matched passage (cut at `guard_until`). A warning farther than that window or on another page
  is not seen; only a configured `cross_check` page is examined for its own passage.
- The 10-day freshness and one-day large-change confirmation can hide a good rate when a site
  is unreachable or when a legitimate promotion starts. That is accepted.
- The Mexico City calendar uses UTC-6 all year (Mexico abolished daylight saving time in 2022).
- Saved-copy runs are an offline check only. Two passes over the same saved copy prove the
  parsing path, not that a live site gave the same value twice.

## Consequences

- The CLI works without a database, secrets, or network when `--saved-pages` is used. No
  database migration or production table is added.
- `rates.json`, `state.json`, and `tasas.json` are the workflow artifacts. The public site
  reads `tasas.json` from the `datos` branch and can fall back to `solo_enlace`. State schema
  version 3 stores the full quote list and withdrawal flag; older version 1 and 2 states are
  still read with their single/quote lists and are conservatively treated as withdrawn until a
  clean publish.
- Changing a pattern, condition, term, discovered link, or official domain is an editorial
  review in Git; no rate value is written to YAML.
- The offline run with the saved evidence publishes 21 of 47 products and hides 26, all
  `link_only`. Finsus Plazo Fijo 360 is `link_only` because the simulator's 8.69% belongs to
  $500,000 (yield $43,450); Kapital 360 reads only the first $1,000-$49,999.99 tier like the
  28/90-day products. Four Stori products are `link_only` without patterns because their only
  leaflet link or needed legal text sits inside a hidden block, so no visible evidence passage
  exists to fingerprint; no exception is made. `Openbank`, `Revolut`, `BBVA`, `Kubo`, `Nu`,
  `Finsus Mis Metas`, and the other link-only products keep explicit reasons.
- Review of 2026-12-29, without any rule change: the two DiDi Cuenta products now read the
  official costs PDF linked from the visible product page (`discover_link`), and `Klar Max` and
  `Ahorro Hey` have reviewed passages with a cross-check. The DiDi leaflet is never the source:
  its stated rate does not match its own GAT. `Ahorro Hey` publishes no GAT because the page's
  GAT footnote names another product. The counts above describe the earlier saved evidence.
- The mutation script over the real saved copies applies 2,738 corruptions across the 21
  published products: rate digits, dropped decimal point, inserted "hasta", swapped rate
  columns/products, changed amounts/numbers, removed required passage, changed term, expired
  date, changed GAT, second reading, hidden wrapper, struck-out HTML, withdrawn then unreachable,
  both passages changed consistently, all 56 warning notices beside the rate for every
  published product, and 30 arbitrary unseen neutral sentences before or after the rate for
  every published product. Every mutation hides (2,717) except the 21 counted honest limits:
  15 isolated GAT-real changes inside the sanity range (not written to `rates.json`) and 6
  no-GAT products whose rate and cross-check change consistently together. The unseen sentences
  are not in the warning word list and all 630 hide with `context_changed`; even an expected
  warning notice beside the rate now changes the fingerprint and hides until reviewed.
- The ADR remains Proposed
  until the owner accepts these rules and tolerances.

## Rejected alternatives

- Requiring human approval for every change: too slow for weekly rates and the owner asked for
  rules to decide alone.
- Storing rate values in YAML: the editorial file would become a second, stale source of truth.
- One single 600-character passage for rate, GAT, condition, and amounts: official pages put
  them in different sections and it left 34 of 47 products unreadable.
- A single download or single passage check: it cannot catch flaky responses, a changed page,
  or a swapped value.
- Accepting “hasta X%” as the rate: it is an upper bound, not an advertised earned rate.
- Retrying blocked pages, ignoring `robots.txt`, or trying another route after 401/403/429 or a
  challenge: it is impolite and unreliable.
- Floating point arithmetic: amounts, rates, GAT, and inflation stay exact `Decimal`.
- Holding only on GAT mismatch or publishing with a warning: a false rate shown to a saver is
  the worst failure, so every failed rule hides the product.
- Guessing a leaflet address or silently reading outside the declared official domains: the
  document must be linked from the official product page inside the declared official domains.
