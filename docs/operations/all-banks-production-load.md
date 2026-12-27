# Production load of all the banks: plan

**Status: prepared, not run.** It needs the owner's explicit approval. Production holds four banks and the system total,
with loans and deposits only. This load adds the other banks (56 in total), and delinquency, ROA, and ROE for all of
them, from January 2022 to September 2026. It needs no migration.

## Before the load

The quality report must be able to finish. With all the banks its query ran for more than 100 seconds on a local copy
without finishing, so the workflow could have stopped after loading and before publishing. The change that adds this
page reads the view once: the whole report takes 4 seconds with the same data, and its 57 months are ready. **This
change must be merged first.**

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
| **Total** | **18,413** (1,044 today) |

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
| Some month | The earlier months are stored; the failed month is not | Run it again: finished months are skipped or do not change |
| Quality report | Facts stored, nothing calculated | Read the reason in the report, fix it, and run it again |
| Some metric | The finished metrics are stored but not published | Run it again |
| Publication | It is one transaction, so nothing changes | Run it again |

In every case **the public table stays as it was** until the last step.

## How to undo it

Facts and decisions are never deleted (see `operational-contract.md`). To undo the load, revoke the new facts: the
database then removes from the public table each metric that uses them, and the earlier values stay.

- **Tested on a local copy:** revoking 23,580 facts took 1 second, removed delinquency, ROA, and ROE from the public
  table, and kept the 12,515 rows that were there before.
- **It must be done in groups of about 2,000 facts.** All of them at once fails with "out of shared memory", because
  each decision takes a lock.
- There is no command for this yet: `mbm review-fact` decides one fact at a time. A bulk undo would be a reviewed script
  with its own approval.
- It does not free the space, and loading the same months again later needs new review decisions.

## Risks

- **No automatic backup is assumed.** Undoing depends on the append-only history, not on a copy.
- The time of the metrics depends on the distance between GitHub and Supabase. Each stored input is one request.
- If CNBV corrected an old month, that month waits for a person and nothing is published until it is decided.
- The public table can be read by anyone with the project's public key. The dashboard itself is not on the internet.
