# Production load of all the banks

**Status: done.** The owner approved one run. Run `52049123996` finished on 27 December 2026 (UTC) in 42 minutes, and the
18,413 public rows equal the local rehearsal. Do not repeat it. The rest of this page is the plan written before the run,
when production held four banks and the system total, with loans and deposits only. This load adds the other banks (56 in total), and delinquency, ROA, and ROE for all of
them, from January 2022 to September 2026. It needs no migration.

## Before the load

The quality report must be able to finish. With all the banks its query ran for more than 100 seconds on a local copy
without finishing, so the workflow could have stopped after loading and before publishing. The change that adds this
page reads the view once: the whole report takes 4 seconds with the same data, and its 57 months are ready. **This
change must be merged first.**

Also check that the Supabase project is active (the free plan pauses it after about a week without use) and that no
database deployment is waiting, because both workflows share one queue.

## Steps

1. On `main`, run the manual workflow `Load CNBV history` with `from_month=2022-01` and `to_month=2026-09`.
2. The workflow does the rest: publish definitions, load the months, check the quality report, calculate metrics, and
   publish them.
3. Compare the public table with the expected rows below, and with CNBV for some banks.

| Metric | Expected public rows |
| --- | --- |
| `loans_market_share` | 2,887 |
| `deposits_market_share` | 2,887 |
| `loans_to_deposits` | 2,658 |
| `delinquency_ratio` | 2,610 |
| `deposits_yoy_growth` | 2,065 |
| `loans_yoy_growth` | 2,018 |
| `return_on_assets` | 1,644 |
| `return_on_equity` | 1,644 |
| **Total** | **18,413** (1,044 before the load) |

The numbers come from the same months on a local copy. They change if CNBV corrects its file before the load.

## Time

About 45 minutes, and the workflow stops at 120. This is an estimate from the first production load (4 minutes 18
seconds for 1,710 facts and 1,044 metric rows), not a measurement:

| Part | First load | Estimate |
| --- | --- | --- |
| Download and read CNBV's file | 2.5 min | 2.5 min |
| Store the facts (41,258 in total) | 45 s | up to 17 min |
| Calculate the metrics | 35 s | about 21 min |
| Publish | 1 s | under 1 min |

The free plan of GitHub Actions has no minute limit for a public repository.

## Space

The complete local database uses 128 MB. The free plan of Supabase
[includes 500 MB of database and 1 GB of files](https://supabase.com/pricing), so about a quarter is used. Supabase's own
internal tables are not in the local number. CNBV's file is 68 MB and is stored once for each different version.

## If it fails halfway

| Where it stops | What is left | What to do |
| --- | --- | --- |
| Download or definitions | No new facts | Run it again |
| Connection or database, in some month | The earlier months are stored; that month is not | Run it again: finished months are skipped or do not change |
| Missing or wrong data in some month | That month is set aside; the others are stored | Fix the cause, run it again, close the blocking issue with `mbm resolve-issue`, and run it again |
| A definition does not match | The load stops there | The same as the previous row |
| Quality report | Facts stored, nothing calculated | Read the reason in the report, fix it, and run it again |
| Some metric | The finished metrics are stored but not published | Run it again |
| Publication | It is one transaction, so nothing changes | Run it again |

In every case the workflow leaves **the public table as it was** until the last step. A manual review between two runs is
different: it can remove public rows at once (see Risks).

## How to undo it

Facts and decisions are never deleted (see `operational-contract.md`). To undo the load, revoke the new facts: the
database then removes from the public table each metric that uses them, and the earlier values stay.

- **Tested on a local copy:** revoking the 39,548 new facts took 3 seconds and left the 1,044 public rows of before.
- **It must be done in groups of about 2,000 facts.** All of them at once fails with "out of shared memory", because
  each decision takes a lock.
- `mbm undo-load` does this in batches (`undo-load.md`). Running it needs its own approval.
- **It blocks later loads.** After an undo, neither this workflow nor the monthly update can publish a window with those
  months until each revoked fact is accepted again. Loading them again does not help, because the values are equal.
- It does not free the space, and the definitions of the new banks and metrics stay published.

So the undo is for wrong data. If only the public view is a problem, it is better to correct and publish again.

## Risks

- **No automatic backup is assumed.** Undoing depends on the append-only history, not on a copy.
- The time of the metrics depends on the distance between GitHub and Supabase. Each stored input is one request.
- **CNBV corrected an old month.** The new value waits for a person, and nothing is published until then. Accepting it
  removes at once the public rows that used the old value; they return with the next calculation and publication.
  Rejecting it leaves the month blocked.
- **Publication could reach the time limit of the database.** It took about 15 seconds locally, but more than 120 without
  planner statistics. Nothing changes if that happens: run `ANALYZE`, with approval, and run the workflow again.
- The public table can be read by anyone with the project's public key. The dashboard itself is not on the internet.
