# ADR 0014: Quality issues and review workflow

- Status: Accepted
- Date: 2026-12-25

## Context

ADR 0004 derives `needs_review` from quality issues plus the absence of an effective acceptance.
ADR 0005 and ADR 0006 require an issue for corrected facts, scope problems, and metric mismatches.
Until now issues had no table, and only review decisions governed what is publishable.

## Decision

### Issues

`audit.quality_issues` is append-only. An issue has a code, a severity, JSON details, the time it was
detected, and at least one link: ingestion run, artifact, reported fact, calculation run, or metric
observation. Severities follow the quality policy of the roadmap:

| Severity | Effect while the issue is open |
|---|---|
| `BLOCKER` | The linked fact cannot be accepted. |
| `REVIEW` | The linked fact cannot be accepted, unless a person settles the issue with that decision. |
| `WARNING` | None. It is visible information. |

An issue about a run or an artifact alone hides no fact: those runs created none. There is no link
to a mapping version, because a wrong mapping is withdrawn by publishing a new version.

### Resolutions

`audit.quality_issue_resolutions` is append-only and holds at most one row per issue. A resolution
has an actor, `HUMAN` or `SYSTEM_POLICY`, a reason, and optionally the review decision that settled
it. An issue is open until its resolution exists. If the problem returns, a new issue is created.

- A human `ACCEPT` or `REJECT` settles the open `REVIEW` issues of that fact in the same transaction.
- `REVOKE` settles nothing.
- A `BLOCKER` never closes through a review decision. A person resolves it first, with a reason.
- A resolution never accepts a fact.
- A system policy may resolve only `WARNING` issues.

### Publication

Review decisions remain the only authority of what is publishable, so the views and as-of functions
of PR16 do not change. The database connects both histories with one rule, checked at commit:

> A fact whose effective decision is `ACCEPT` has no open `BLOCKER` or `REVIEW` issue.

Therefore an issue on an accepted fact must be stored together with a `REVOKE`. The earlier accepted
version of the chain, if any, is publishable again, as with any revocation. After a false alarm the
fact needs a resolution and a new human `ACCEPT`.

`mbm flag-fact` stores the issue and the `REVOKE` for a person. `mbm list-issues` shows the open
issues, and `mbm resolve-issue` closes one.

Canonical observations read the publishable facts, so new metric calculations follow the same rule.
Stored metric observations stay unchanged. The serving layer must check their inputs and their own
open issues before it publishes them.

### Writers

| Event | Code | Severity |
|---|---|---|
| Fact that replaces another | `source_revision`, `extraction_correction` | `REVIEW` |
| Root fact of a package without the eligibility of ADR 0012 | `package_not_eligible` | `REVIEW` |
| Ingestion run stopped by a source, identity, scope, or determinism problem | the run error code | `BLOCKER` |
| Metric value that cannot be calculated | the skip reason | `WARNING` |

A run stopped by an operational problem creates no issue; the run already records it. Operational
codes are a closed list: `database_failed`, `internal_error`, `interrupted`, `definitions_changed`,
`artifact_retrieval_failed`, `artifact_transport_failed`, and `artifact_http_status`. A code that is
not in the list creates an issue.

The issue is stored in the same transaction as its fact or as the final status of its run.

A metric also reports an institution with no input at all. The expected institutions are those with
a regulatory registration valid at the period. The periods are those with any input, any stored
value of the metric, or an open gap, so a month that loses all its data is reported too. The same open gap is not repeated by later runs, and the policy `metric_gap_closed` resolves
it when the gap no longer exists.

## Invariants

- No fact stores a review or quality status.
- An issue and a review decision on the same fact are serialized by the same advisory lock. A
  `BLOCKER` or `REVIEW` issue and an `ACCEPT` also require a `READ COMMITTED` transaction.
- A decision taken before an issue was detected cannot settle it.
- Every pending fact created by the slice writer has an open issue that explains it.

## Consequences

What was publishable at a past cutoff still depends on decisions alone. A writer that forgets the
`REVOKE` cannot store its issue, so an accepted fact with a known problem cannot exist.

## Rejected alternatives

- A status column on issues: it erases when and why an issue was open.
- Publication views that also read issues: two authorities could disagree, and production does not
  allow replacing a view in place.
- Resolving a blocker through `ACCEPT`: one action would hide two different judgements.
- Hiding the whole chain while its newest version has an issue: a false alarm would withdraw data
  that was already reviewed.
