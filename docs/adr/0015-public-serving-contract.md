# ADR 0015: Public serving contract

- Status: Accepted
- Date: 2026-12-26

## Context

The dashboard needs one public, read-only surface. Review decisions decide what is publishable
(ADR 0014), and stored metric observations never change (ADR 0013). Something must connect both, so
that a public reader never sees a value whose inputs are no longer accepted.

## Decision

### Contract

`public.regulatory_bank_metrics_v1` holds one row per metric, institution, and month. Each row shows
the exact value, the reporting scope, the comparability, the methodology, and its inputs. An input
shows:

- its role, canonical concept, value as text, unit, fact number, mapping version, and comparability;
- when it was accepted and by whom: `HUMAN` or `SYSTEM_POLICY`, never the person or the reason;
- the codes of its source, registration, and source concept;
- the source file with its URL, SHA-256, first observation, and position inside the file.

The table is a rebuildable copy, not an authority. `anon` and `authenticated` can only read it, and
cannot reach any internal schema. `public.bank_metrics` stays untouched.

### What is current

`serving.current_metric_observations` returns a stored value only if:

- its metric definition is the latest version. Only active versions can have values;
- each input is the only canonical observation of its role, with the same mapping version;
- no `BLOCKER` or `REVIEW` issue is open on the value itself.

`serving.publishable_bank_metrics_v1` adds the public columns. It also requires that the latest
definitions of the institution and of the scope are active.

ADR 0018 adds second versions of both views. Publication and withdrawal use them. They accept inputs
of another institution or month, and each input also shows its `institution_code` and `period_end`.

### Publication

`mbm publish-metrics` makes the table equal to that view in one transaction. Readers see the previous
content or the new one. A row that did not change keeps its publication time.

### Withdrawal

A decision that ends the validity of a public value removes its row in the same transaction:

- `REVOKE` or `REJECT` removes the rows that use the fact;
- `ACCEPT` of a revision removes the rows that use the version it displaces;
- `ACCEPT` of a competing fact removes the rows whose input becomes ambiguous;
- a `BLOCKER` or `REVIEW` issue on a metric value removes that value.

Only values that are no longer current are removed. Accepting an older version changes nothing while
a newer one is accepted.

A withdrawn month stays empty until the metric is calculated and published again. An empty cell is
honest; an old value presented as current is not.

Definitions do not withdraw rows by themselves. After publishing definitions, run the calculation and
the publication again.

### Locks

Publishing takes the definitions lock shared and then the public metrics lock exclusively. A
withdrawal takes the public metrics lock shared. A revocation therefore commits before the
publication reads, or waits and then removes the new row. A withdrawal requires `READ COMMITTED`.

### Faster views

`serving.current_publishable_facts` compares every accepted fact with every other one. With 16,632
synthetic facts one read took between 20 and 40 seconds. Production does not allow replacing a view,
so `serving.current_publishable_facts_v2` and `semantic.canonical_observations_v2` return the same
rows and take under one second. New readers use v2. The v1 views stay, and tests compare both.

## Consequences

- Writers of review decisions need the right to delete rows of the public table.
- The public table says nothing about months without a value. Open `WARNING` issues explain them, and
  they are private.

## Rejected alternatives

- A public view over the internal tables: it needs either public access to them or a view that
  ignores row security.
- Removing revoked values only at the next publication: a rejected value could stay public for days.
- Keeping the previous value while a revision waits for its calculation: the reader cannot know that
  it was replaced.
