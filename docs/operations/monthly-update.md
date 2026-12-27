# Monthly CNBV update

This workflow is manual only. It is not scheduled on purpose.

## What it does

1. A manual run from `main` starts the `Monthly CNBV update` workflow.
2. The `window` job runs `mbm closed-months --source cnbv_portfolio --count 13`. This is a
   read-only observation of the official CNBV package with no database or secrets. It prints
   `from_month` and `to_month`, where `to_month` is the month before the newest month in the
   package and `from_month` is 12 months earlier, never before 2022-01.
3. The `load` job calls the `Load CNBV history` workflow with those two months. The called
   workflow uses the `production` environment and its secrets.
4. The called workflow publishes the reviewed definitions, runs the following command, and
   writes the full `mbm backfill-report` quality report to the log and job summary:

   ```text
   mbm backfill --source cnbv_portfolio --from <from_month> --to <to_month> --store supabase --closed-months-only
   ```
5. Only when the report is ready does it run `mbm calculate-metrics` and `mbm publish-metrics`.

## Why 13 months are read again

CNBV overwrites its cumulative file in place and can correct past months, so each run reads the
last 13 closed months again. If the file is new, every month is processed again and equal values
end as `no_change`. If the file is the same as in an earlier completed load, its months are
`skipped`. A correction older than 13 months is outside this window: use the `Load CNBV history`
workflow manually for that month.

## When CNBV corrected a past month

A corrected value is stored but stays pending: a person must decide it. Its month is blocked, so
**no metrics are calculated or published, not even for the new month**. Running the workflow again
does not help. See the open issues with `mbm list-issues`, decide the value with `mbm review-fact`,
close the issue with `mbm resolve-issue`, and then run the workflow again.

## What happens on failure

If the observation, the load, or the quality report fails, the job fails. The report still runs
after a failed load, and any month that is not ready blocks the run. The `calculate-metrics` and
`publish-metrics` steps do not run, so nothing new is published to the public metrics dataset.

## How to run by hand

On GitHub, open Actions, select `Monthly CNBV update`, choose `Run workflow` on `main`. To see the
window locally without writing anything, run this command. It reads the whole official file and took
about 10 minutes in a local test:

```text
uv run mbm closed-months --source cnbv_portfolio --count 13
```

## Activating it

The owner must decide the day of the month when the update should run. Activation is a separate
reviewed change that adds a `schedule` trigger; this workflow has none.

## Scope

This workflow covers only the CNBV portfolio source (`cnbv_portfolio`). It does not load the
capital, SOFIPO, or Banxico indicators (`official-indicators.md`).
