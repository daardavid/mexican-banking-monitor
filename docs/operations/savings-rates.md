# Advertised savings rates

`mbm read-savings-rates` reads advertised deposit rates from official institution pages and
decides whether each rate is published, held, or hidden. Rules decide alone; there is no human
approval step. Hiding a good rate is acceptable; showing a false rate is the worst failure. See
ADR 0026 (Proposed) for the rationale and rules.

## Configuration

`config/savings_rates.yml` is validated by strict Pydantic models with `extra=forbid`.
`mbm validate-config` validates it together with the editorial bundle when present.

- Institutions declare `id`, Spanish `name`, `kind` (`banco` or `sofipo`), official https
  `official_domains`, optional `official_asset_domains`, `public_url`, and optional `link_only`
  with `link_only_reason`. Nu is `link_only` because its site rejects automated reading.
  `official_asset_domains` are accepted only for a PDF or JSON document reached through
  `discover_link` from a page on an official domain, or for a `script_document` and the script
  that names it, and for their redirects. They are never accepted for `source_url`,
  `public_url`, the public `url` sent to savers, a `cross_check` URL, or an HTML page.
- Products declare `id`, `institution_id`, Spanish `name`, `term_days` (null means on-demand),
  Spanish `conditions`, exact decimal strings `min_amount`/`max_amount`, `rate_kind`
  (`fija`, `promocional`, `no_dice`), `compounding` (`daily`, `weekly`, `monthly`, `at_term`),
  `source_url`, `format` (`html`, `pdf`, `json`), evidence, required `context_fingerprints`
  for products with patterns, optional `cross_check`, optional `valid_until_pattern`, optional
  `expected_warnings`, optional `guard_until`, and optional `link_only` with `link_only_reason`.
  Products without patterns are `link_only` and must not declare `context_fingerprints`.
- Evidence is composed of bounded regexes, each matched passage at most 600 characters and no
  `*`, `+`, or open-ended `{n,}` quantifiers, over normalized page text (no script/style,
  collapsed spaces, NFC):
  - `pattern`: must contain named group `rate`, anchored to the product/tier label and/or term
    header; may also contain `gat_nominal` and `gat_real` when the same passage has the GAT.
  - optional `gat_pattern`: a separate bounded passage (or two bounded table-row passages, one
    for nominal and one for real) with `gat_nominal` and `gat_real`, anchored to the same
    product/tier and term. The GAT rule links the rate and GAT passages.
  - `requires`: list of bounded patterns that must each be on the same document (product title,
    on-demand wording or term, condition, minimum/maximum). Any missing passage hides with
    `quote_found`; two different matched values also hide.
  - Gaps between matched parts are literal page text, with bounded wildcards only for dates
    or numbers that may legitimately vary. Arbitrary `.{0,N}` gaps are rejected.
  - All matched passages are stored in the state (`quotes` list, state schema version 3). The
    primary `quote` remains the rate passage.
  - `context_fingerprints` maps each evidence passage (`pattern`, `gat_pattern`, each
    `requires` entry by position, `cross_check`, and `valid_until`) to the lowercase hexadecimal
    SHA-256 of the skeleton of the visible text from 300 skeleton characters before to 300 after
    the match, with the same `guard_until` cut as the warning guard and outer edges cut at word
    boundaries. The skeleton is `normalize_text`, casefold, every number (digits with
    separators) replaced by `#`, every month name or abbreviation next to a number or
    `de`/`del` replaced by `M`, and spaces collapsed. The window comes from the skeleton of the
    page, not raw offsets, so a longer/shorter number or a different month name does not shift
    the text. A passage regex with several matches hashes the ordered skeleton windows of all
    of them. Every declared passage must have its fingerprint; a missing or extra fingerprint
    is a validation error. At run time a missing or different fingerprint hides the product
    with `context_changed`.
- No rate value is stored in YAML. Every number in `conditions`, `min_amount`, `max_amount`, and
  `term_days` of a readable product must appear as a literal in `pattern`, `gat_pattern`, or
  `requires`. Normalization treats `$10,000` as `10000`, and `$2 mil` as `2000` (only the word
  `mil` right after the number; `mil millones` and other words are not read as thousands);
  `un año` or `12 meses` are accepted for 360/365-day terms; `3 meses` stands for exactly 90 days and `1 año` for exactly 365; an exclusive lower bound like "saldo que excede $10,000" may be stored as
  `10000.01` while `10,000` is still required in the evidence. Link-only products are exempt
  from the literal check but their conditions must still be clean.
- `conditions` contains only lasting conditions in Spanish. Calculation dates, leaflet dates,
  "vigencia", "la página oficial mantiene...", and similar notes are rejected by validation.
  `expected_warnings` may list an exact warning literal only when the same literal appears in
  `conditions` and tells the saver about it. `guard_until` is an explicit literal without rates
  (a next-product label, or the trailing text of the previous promotional paragraph) that bounds
  a neighbour note on a real saved page without weakening the global guard. Neither `guard_until`
  nor `expected_warnings` may contain a percentage (`%` or `por ciento`).
- Stori leaflet discovery patterns match any edition with `\?v=[0-9]{8}`, so two different
  editions in the page links are ambiguous and hide the product.
- `discover_link: {pattern}` reads the real document linked from an HTML product page. The
  reader resolves `href` values against the page URL, keeps https links inside the
  institution's official domains, and also keeps a PDF or JSON link on a declared
  `official_asset_domains` host, and requires exactly one distinct resolved link matching the
  pattern. Zero or 2+ matching links hide the product with `quote_found`. The document
  format is inferred from its path extension (`.pdf`, `.json`, otherwise HTML). The saved-pages
  map maps the real document URL to its local copy, while the official URL shown to users stays
  the public product page. If the saved evidence does not show where the document lives, the
  HTML page is used if it has rate and GAT; otherwise the product stays `link_only` with reason
  `address of the document not found`.
- A configured `cross_check` must match and agree with the rate even when the primary source
  publishes a GAT, so a product page that changes stops an older linked document from publishing.
- `script_document: {url, script_pattern}` reads a `.json` or `.pdf` document whose fixed
  address the official page does not link in its HTML but names in one of its scripts. It needs
  `format: html` for `source_url`, excludes `discover_link`, and `url` must be on a declared
  asset domain. On every reading: exactly one `<script src>` of `source_url` (not inside
  `<template>` or `<noscript>`) must match the whole `script_pattern`; that script is fetched
  from an official or declared asset domain with the usual `robots.txt` and size rules; it must
  contain the exact `url` as a quoted string; then the document is read, with redirects only
  inside asset domains. Any failure hides the product with reason `script_document` (plus the
  reader code when a fetch failed). Unlike other products, an outage never reuses the earlier
  value. The script is held in memory only, because it can carry third-party keys: it is never
  stored, printed, or sent, and neither is the document address. When the site moves to a new
  document address, the product hides until `url` is reviewed.
- Compounding must be what the page says or the convention that makes the published GAT agree
  within rounding tolerance. Where the page does not state a convention and the published GAT
  selects one, the YAML has the comment `compounding inferred from the published GAT`; the GAT
  rule then guards later changes rather than the first value.
- A product that cannot be anchored honestly to bounded passages on the official document stays
  `link_only` with a clear reason instead of using a weak pattern.

## Command

```text
mbm read-savings-rates --output rates.json --state state.json
  [--previous-state state.json] [--saved-pages map.json] [--reading reading.json]
  [--config-dir config]
mbm report-savings-rate-drops --current-reading reading.json --output drops.md --drops drops.json
  [--previous-reading reading.json] [--previous-rates rates.json]
  [--previous-state state.json] [--previous-drops drops.json]
```

The command uses no database and no secrets. In normal mode it uses a polite httpx reader:

- generic User-Agent;
- `robots.txt` through `urllib.robotparser`: 401/403/5xx or unreachable robots means do not
  read the page; 404/410 means allowed;
- one awaitable pause between requests to the same host;
- connection/read timeout and a maximum page size;
- redirects followed manually only when every hop is https and inside the institution's official
  domains;
- 401/403/429 or a challenge page is `blocked`: no retry and no alternate route;
- each page is downloaded at most once per pass; the command makes two passes and compares the
  two readings; a document discovered through `discover_link` is downloaded in the same pass;
- PDF text is extracted with `pdfplumber`, HTML is parsed with `HTMLParser`: hidden or
  struck-out subtrees (`hidden`, `aria-hidden="true"`, inline `display:none`/`visibility:hidden`,
  `<del>`, `<s>`, `<strike>`, `<template>`, `<noscript>`) are skipped, void tags are handled,
  and visible text plus string values serialized in a visible Next.js `__NEXT_DATA__`
  application/json script are read (ordinary script/style code is excluded); JSON is read as
  normalized text. If needed legal text or a leaflet link is inside a skipped block, the product
  is hidden without exception.
- HTTP 200 is a challenge only when `cf-mitigated` contains `challenge`, the title is a known
  challenge title (`Just a moment`, `Attention Required`, `Access Denied`, `Un momento`), or
  visible text is under 1,000 characters and contains a challenge marker. Normal pages loading
  reCAPTCHA or Cloudflare scripts are not blocked. HTTP 401/403/429 remain `blocked` with no
  retry and no alternate route.

The review command prints the current fingerprints and skeleton windows for every readable
product and never writes the configuration:

```text
mbm savings-rates-context [--saved-pages map.json] [--config-dir config]
```

Run it offline from the saved copies or live from the polite reader. It can also load a
configuration whose fingerprints are not committed yet. Copy the reviewed fingerprints into
`config/savings_rates.yml` by hand in a reviewed pull request; the command does not update the
YAML.

`--saved-pages map.json` reads local copies instead of the network. The JSON map is
`{"https://official.example/page": "relative/or/absolute/file"}` and maps the real document URL
(e.g. the linked leaflet PDF) to its saved copy. This mode is for tests and offline checks; two
passes over the same saved copy are not proof of a live second read.

## Rules

Every rule is evaluated and every failed rule hides the product with its stable reason code:

- `official_domain`: https and final host after redirects inside the institution's official
  domains.
- `quote_found`: exactly one distinct match for `pattern`, valid `gat_pattern` captures, every
  `requires` passage present, and exactly one official discovered link when `discover_link` is
  set; multiple different values or missing passages are hidden.
- `context_changed`: the structural guard checks every configured evidence passage before the
  word guard. Each passage match must have the fingerprint stored in `context_fingerprints`;
  missing or different fingerprints hide the product. Any new or changed words within the
  300-character skeleton window change the fingerprint, whatever they say, including text that
  would otherwise be an `expected_warnings` exception. Changed numbers or dates of the same
  shape do not change it, so those still go through the other rules.
- `in_force`: the page validity date is not past; a page with no validity date is allowed and
  recorded as absent. Validity text present on a product page is captured with
  `valid_until_pattern`, including dates written `02 de Febrero del 2027`.
- `warning_text`: the word guard is the second layer over the visible text from 300 characters
  before to 300 characters after every matched passage. It hides the product when it finds:
  - an end date in the past or without a year: any `hasta <date>` with or without `vigente`,
    direct `vigencia`/`vigente al`/`válido` date, or the end of a `vigente`/`válida del X al Y`
    range. Two-digit years, abbreviated months, and month-only dates are read (month-only end
    date = last day of the month; start date = first day).
  - any date range `del <date> al <date>` without `vigente`/`válido`, using the same coverage
    test (start after the reading date, end before it, or a date without a year).
  - a start date in the future or without a year: `inicia`, `a partir de`, `desde`, and
    `vigente`/`válido`/`vigencia del` date or range.
  - word stems `termin-`, `finaliz-`, `conclu-`, `expir-`, `venci-` (not `vencimiento`),
    `cancelad-`, `descontinuad-`, `suspendid-` (including `suspendimos`), `agotad-`, `caducad-`,
    and `retirad-`; `ya no se ofrece`, `ya no está disponible`, `ya no aplica`, `no vigente`,
    `fuera de vigencia`, `deja`/`dejó`/`dejamos de`, `por primera vez`, `próximamente`,
    `solo por hoy`, and `hasta agotar`; new-customer and first-time wording
    (`nuevos`/`nuevas` usuarios/clientes/cuentas, `nuevo ingreso`, `primera inversión`,
    `primera contratación`, `primer mes`, `primeros N` or a written-number días/meses,
    `N primeros meses`, and `por N meses`); `fin de <mes>`; `bienvenida`; or
    `por tiempo limitado`. Ordinary legal text such as `al vencimiento` and `por 30 días` is
    not a warning. `no disponible` hides only when `producto`, `tasa`, `oferta`, or `promoción`
    is in the same sentence.
  An exact literal listed in `expected_warnings` skips only the word guard, only when
  `conditions` also tells the saver about it; it never skips `context_changed`. `guard_until`
  bounds both the word and fingerprint windows at the configured literal without rates.
- `gat_matches`: GAT nominal must match
  `((1 + rate*d/360)^(360/d) - 1)` in exact `Decimal`, with `d` = 1 daily, 7 weekly, 30 monthly,
  or `term_days` at term, tolerance 0.005 percentage points (published GAT rounding). With both
  GAT nominal and real, implied inflation `(1 + gat_nominal)/(1 + gat_real) - 1` must be between
  2% and 8%.
- `confirmed_by_second_method`: when the page publishes no GAT, a `cross_check` from a different
  passage or page of the official site must confirm the same rate; no cross-check hides it.
- `two_readings`: the two downloads in the run must give the same values and discovered link.
- `plausible`: `0 < rate <= 20`.
- `large_change`: a change versus the last published value over 1 percentage point or over 20%
  of the value is held until a reading on a later Mexico City calendar day gives the same new
  value.
- `freshness`: a published rate expires at `min(validity date, last good reading + 10 days)`.
  An unreachable or blocked page reuses the previous value only when the previous result was
  published and not expired. Any hidden or held result marks the value withdrawn so a later
  outage cannot bring it back; `last_published` remains only for `large_change`. Any other
  failed rule hides immediately.

Reader failures use `unreachable`, `blocked`, `robots_disallowed`,
`redirect_outside_official_domain`, `redirect_loop`, `too_large`, `invalid_content`,
`http_error`, and `link_only` (with the configured reason detail). `script_document` marks a
failed script-named document chain; its detail names the step and carries no address.

## Output

`rates.json` follows exactly the public site contract:

```json
{"generado":"YYYY-MM-DD","tasas":[{"id":"...","institucion":"...","tipo":"banco","producto":"...","tasa_anual_pct":"7.50","tipo_tasa":"fija","plazo_dias":null,"condiciones":"...","monto_minimo_mxn":"100","monto_maximo_mxn":"30000","gat_nominal_pct":"7.76","url":"https://...","leida_el":"YYYY-MM-DD","vence_el":"YYYY-MM-DD","cita":"..."}],"solo_enlace":[{"institucion":"...","producto":"...","url":"https://...","motivo":"..."}]}
```

Decimals are strings, `plazo_dias` is an integer or null, and `url` is the product's public
page. `gat_real` is read for the inflation sanity check but never written to `rates.json`;
quotes, hashes, GAT real, and state remain in `state.json`.

`state.json` stores per-product `last_published` (also the `large_change` baseline),
`pending_change`, `withdrawn`, and `needs_confirmation` (schema version 3; versions 1 and 2 are
read conservatively). `parse_previous_state` accepts a rate only when `0 < rate <= 20`, reading
dates not in the future, and expiry at most reading date + 10 days. If `--previous-state` is
supplied but missing, corrupt, or unreadable, that run never publishes: readable values are kept
as `pending_change` and held with `previous_state_unreadable` until a later Mexico City day
confirms the same value. If the site is also down, the product stores `needs_confirmation` so
the first value read later is held as a pending change until another Mexico City day confirms
it. Without `--previous-state` the run is a true first run and may publish.
The command prints one line per product and a table of counts by status and reason. When a
product is hidden, the line also includes the technical detail, including the HTTP status or
error class of `robots.txt` for `robots_disallowed`. That detail never includes page content or
secrets.

`--reading reading.json` writes the current publication snapshot used by the drop report:
product id, institution, product name, official URL, whether it was published, reason codes,
and the technical detail. Older artifacts without `reading.json` still work: the drop command
can take the previous `rates.json` or `state.json`.

`mbm report-savings-rate-drops` compares the previous reading with the current one. A drop is a
product published in the previous reading that is not published now. The Markdown report lists
every currently dropped product until it is published again: institution, product, cause code,
a plain Spanish explanation, the official URL, and the robots detail when that is the cause.
A product that was never published is not a drop. The first run has no drops. `drops.json`
keeps the open list in the same artifact so a later day still reports an unchanged drop.

## Workflow

`.github/workflows/read-savings-rates.yml` runs every day at 14:17 UTC and by
`workflow_dispatch`. Top-level permissions are `contents: read` and `actions: read`. The `read`
job uses no secrets, pins the same actions as the other workflows, downloads `state.json`
from the newest `savings-rates` artifact of `main` (it exists as soon as the reading succeeded)
and the built-in token, runs the CLI, writes `reading.json` and the drop report, exports
`tasas.json` with `mbm export-public-rates --rates rates.json --output tasas.json`, and uploads
`rates.json`, `state.json`, `tasas.json`, `reading.json`, `drops.json`, and `drops.md` with
90-day retention. No successful run is a true first run; a previous run whose artifact cannot
be downloaded or lacks `state.json` fails the job instead of silently starting over. The
separate `publish` job needs the read job, runs only from `main` in the non-fork repository
with job-level `contents: write` and no secrets, checks the new file with `mbm check-public-data`
through `scripts/publish_public_data.sh`, and publishes only `tasas.json` to the orphan `datos`
branch without force (ADR 0027, `docs/operations/public-data.md`). The separate `report-drops`
job also needs only the read job, runs only from `main` in the non-fork repository, and has
job-level `contents: read` plus `issues: write`. It keeps exactly one open issue, found by the
label `savings-rate-drop`: it creates the issue when there are drops, edits the same issue in
place when the list changes, and closes it when none remain. It does not add a comment per run.
The issue body is passed with `--body-file`. A failure of `report-drops` does not block
`publish`. Both workflows share concurrency group `public-data` without cancellation. The read
job never writes to the database; publication writes only the public `datos` branch, not the
database.
With one reading per day, a large change stays hidden until the next day's reading confirms it.
After a failed reading, rates still expire on day 10 and show only the link until the next good
reading. If more than 90 days pass without a successful run, the old state artifact expires
and the job fails: delete that old run on GitHub, so that the next one starts as a first run.

First run on GitHub, 28 December 2026 (UTC): 18 rates passed with the same values as on the
owner's computer, where 21 passed. The three Kapital rates stayed link-only because GitHub's
server could not get permission from that site's `robots.txt`. It is not worked around. Later
runs record the HTTP status or error class of that `robots.txt` check. GitHub pauses schedules
of public repositories after 60 days without repository activity.

## Laptop runner and GitHub backup

The owner's computer is the main reader, because some sources (Kapital) do not open from
GitHub runners. `scripts/register_savings_rates_task.ps1` creates a dedicated clone in
`C:\Code\mbm-tasas-runner\repo` and the Windows task `MBM tasas diarias`: daily at 09:00,
run as soon as possible after a missed start, only with network. The script itself tries up to
three times, ten minutes apart. It runs
`scripts/local_savings_rates.sh`, which resets that clone to `main`, reads, publishes
`tasas.json`, and keeps the drop issue. State is in `state\` and logs (30 days) in `logs\`.
The script refuses to run outside a folder marked `.mbm-runner`. It uses the `gh` login of
`daardavid`; no key is stored. The task runs only while that Windows user is signed in.

The workflow's `gate` job skips the reading while the laptop's last publication (a `datos`
commit ending in `(laptop)`) is at most five days old. Older than that, GitHub reads and
publishes as a backup and opens one `laptop-stale` issue, which it closes when the laptop
publishes again. A manual workflow run always reads and can replace the laptop's file until
the next laptop run. The backup starts from the last GitHub state, not the laptop's.

Stop the runner with `Unregister-ScheduledTask -TaskName "MBM tasas diarias"`.

## Limits

The context guard fails closed: a harmless rewording near a rate hides it with
`context_changed` until the maintainer reviews the skeleton text and updates the fingerprint
in a reviewed pull request. The context and word guards only see the 300-character skeleton
window around each matched passage (cut at `guard_until`); a warning farther than that window
or on another page is not seen, except that a configured `cross_check` page is checked for its
own passage. Four Stori products whose needed text sits in hidden HTML blocks have no visible passage
to fingerprint, so they stay `link_only` without patterns. The two DiDi Cuenta products read the
official costs PDF found through `discover_link` on the product page.

The rules cannot detect an institution that publishes a wrong rate consistently on all pages,
with matching GAT and cross-check and identical readings. A product without GAT can also agree
with its cross-check on the same changed value in one run; the mutation script counts that
case separately. An isolated change to GAT real that still implies inflation between 2% and 8%
cannot be distinguished from the real page value, but GAT real is never written to
`rates.json`. Products without honest bounded evidence or a real linked document stay
`link_only`. A blocked or unreachable site hides or expires a good rate, which is the accepted
trade-off.
