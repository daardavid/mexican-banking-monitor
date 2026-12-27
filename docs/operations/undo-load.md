# Undo one CNBV load

This manual operation undoes one `cnbv_portfolio` load by appending human `REVOKE`
review decisions. Facts are never deleted. The database withdrawal trigger removes the public
metric rows that use a revoked accepted fact.

## 1. Dry run first

Run from `main` in the `Undo CNBV load` workflow with `execute` left false, or run the command
locally without `--execute`:

```text
mbm undo-load --source cnbv_portfolio --git-sha <git_sha> --since <since> --until <until>
```

The dry run prints one `name: value` line per summary field and says that nothing was changed.
Check `runs`, `facts`, `accepted_by_system`, `accepted_by_person`, `already_revoked`, `other`,
`fact_ids_sha256`, `public_rows_affected`, and `public_rows_total`. The selection window must
contain exactly one whole load and cover at most 24 hours. It refuses if there is no run, another
git SHA, a non-backfill run, a running run, two loads, or only a part of a load. Compare `window_run`
with the last line of the load log (`backfill total: window_run=...`). A load that was interrupted and
started again is two loads and needs two undos.

The workflow shares its queue with the loads and the database deployments. GitHub keeps only one
waiting run and cancels the earlier one, also for a dry run. Start it only when nothing is waiting.

A load that was killed or reached its time limit leaves its last run as `running` forever. When the
workflow of that load has ended, add `--include-unfinished` (or that input of the workflow), both in
the dry run and in the execution.

## Finding git_sha, since, and until

Open the workflow run that loaded the data (`Load CNBV history` or `Monthly CNBV update`).
`gh run view <id> --json headSha,jobs` gives the full SHA and the UTC times of each step. Its commit SHA in the
run page is the 40-character lowercase `git_sha`. Its job and step log timestamps in UTC bound the
runs: use the time just before the `Load the months` step started as `since`, and the time that
step finished as `until` (the end is exclusive, and `until` cannot be in the future). If several
loads ran in the same day, narrow the window to the exact load by its log timestamps.

## 2. Execute

Pass the summary values from the dry run and the four required options:

```text
mbm undo-load --source cnbv_portfolio --git-sha <git_sha> --since <since> --until <until> \
  --execute --expect-facts <facts> --expect-sha256 <fact_ids_sha256> \
  --actor <actor_key> --reason <reason>
```

The command inspects again and refuses before writing anything if the fact count or
`fact_ids_sha256` differs from the dry run. It appends `REVOKE` decisions only for facts whose
current head is an automatic policy `ACCEPT`, in fact-id order and in committed batches. Facts
accepted by a person are never revoked; they are only counted. The report prints the counts and
the public rows that remain.

## 3. After an interruption

Every batch commits on its own. If a batch fails, the error says how many facts were already
revoked and that the command can be repeated. Repeat the same command with the same
`--expect-facts` and `--expect-sha256`: facts and their hash do not change, already revoked facts
are skipped, and only the remaining automatic accepts are revoked. A repeat after a complete undo
revokes 0 facts.

## 4. Take back an undo

Run the same selection again with `--execute`, the same `--actor`, a new `--reason`, and
`--restore-reason` with the exact reason that the undo recorded. It accepts again only the facts that
this undo revoked, and refuses if one of them has an open `BLOCKER`. Then run `mbm calculate-metrics`
and `mbm publish-metrics`, or the load workflow, to bring the public rows back. The restored facts now
have a decision of a person, so a second undo does not touch them, and the public `inputs` of those
rows show `accepted_by: HUMAN` and a new `accepted_at`. The dry run does not take `--restore-reason`:
its `already_revoked` count tells how many facts of the load are revoked.

## Limits

- Pending facts (`other`) and facts accepted by a person stay as they are.

- After an undo, the quality report blocks those months: neither the load workflow nor the monthly
  update can publish a window that has them until the undo is taken back (section 4). Loading the same
  values again does not accept them.
- The space is not freed: facts, decisions, and evidence stay in the database because history is
  append-only.
- Published definitions, mappings, and metric definitions stay as they are. No migration is run.
