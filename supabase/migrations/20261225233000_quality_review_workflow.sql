begin;

set local search_path = public, extensions, pg_catalog;

create table audit.quality_issues (
    quality_issue_id bigint generated always as identity primary key,
    issue_code text not null,
    severity text not null,
    details jsonb not null default '{}'::jsonb,
    detected_at timestamptz not null default pg_catalog.clock_timestamp(),
    ingestion_run_id uuid,
    source_artifact_id uuid,
    reported_fact_id bigint,
    calculation_run_id uuid,
    metric_observation_id bigint,
    constraint quality_issues_ingestion_run_fkey
        foreign key (ingestion_run_id)
        references audit.ingestion_runs (ingestion_run_id),
    constraint quality_issues_artifact_fkey
        foreign key (source_artifact_id)
        references evidence.source_artifacts (source_artifact_id),
    constraint quality_issues_fact_fkey
        foreign key (reported_fact_id)
        references reported.reported_facts (reported_fact_id),
    constraint quality_issues_calculation_run_fkey
        foreign key (calculation_run_id)
        references metrics.calculation_runs (calculation_run_id),
    constraint quality_issues_metric_observation_fkey
        foreign key (metric_observation_id)
        references metrics.metric_observations (metric_observation_id),
    constraint quality_issues_code_valid
        check (
            char_length(issue_code) <= 64
            and issue_code ~ '^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$'
        ),
    constraint quality_issues_severity_valid
        check (severity in ('BLOCKER', 'REVIEW', 'WARNING')),
    constraint quality_issues_details_object
        check (jsonb_typeof(details) = 'object'),
    constraint quality_issues_linked
        check (
            num_nonnulls(
                ingestion_run_id,
                source_artifact_id,
                reported_fact_id,
                calculation_run_id,
                metric_observation_id
            ) > 0
        )
);

create table audit.quality_issue_resolutions (
    quality_issue_id bigint primary key,
    resolved_at timestamptz not null default pg_catalog.clock_timestamp(),
    actor_kind text not null,
    human_actor_key text,
    policy_implementation_key text,
    policy_implementation_version text,
    policy_git_sha text,
    reason text not null,
    review_decision_id bigint,
    constraint quality_issue_resolutions_issue_fkey
        foreign key (quality_issue_id)
        references audit.quality_issues (quality_issue_id),
    constraint quality_issue_resolutions_decision_fkey
        foreign key (review_decision_id)
        references audit.review_decisions (review_decision_id),
    constraint quality_issue_resolutions_actor_shape_valid
        check (
            (
                actor_kind = 'HUMAN'
                and human_actor_key is not null
                and policy_implementation_key is null
                and policy_implementation_version is null
                and policy_git_sha is null
            )
            or
            (
                actor_kind = 'SYSTEM_POLICY'
                and human_actor_key is null
                and policy_implementation_key is not null
                and policy_implementation_version is not null
                and policy_git_sha is not null
            )
        ),
    constraint quality_issue_resolutions_human_actor_key_valid
        check (
            human_actor_key is null
            or (
                char_length(human_actor_key) <= 128
                and human_actor_key ~ '^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$'
            )
        ),
    constraint quality_issue_resolutions_policy_key_valid
        check (
            policy_implementation_key is null
            or (
                char_length(policy_implementation_key) <= 128
                and policy_implementation_key ~ '^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$'
            )
        ),
    constraint quality_issue_resolutions_policy_version_valid
        check (
            policy_implementation_version is null
            or (
                char_length(policy_implementation_version) <= 128
                and btrim(policy_implementation_version) <> ''
            )
        ),
    constraint quality_issue_resolutions_policy_git_sha_full
        check (
            policy_git_sha is null
            or policy_git_sha ~ '^(?:[a-f0-9]{40}|[a-f0-9]{64})$'
        ),
    constraint quality_issue_resolutions_reason_valid
        check (
            btrim(reason) <> ''
            and char_length(reason) <= 512
            and reason !~ '[[:cntrl:]]'
        )
);

create function audit.enforce_quality_issue_insert()
returns trigger
language plpgsql
as $$
begin
    if new.reported_fact_id is not null then
        -- Review decisions of the same fact take this lock too.
        perform pg_catalog.pg_advisory_xact_lock(new.reported_fact_id);
    end if;
    new.detected_at := pg_catalog.clock_timestamp();
    return new;
end;
$$;

create trigger quality_issues_enforce_insert
before insert on audit.quality_issues
for each row execute function audit.enforce_quality_issue_insert();

create function audit.enforce_quality_issue_resolution_insert()
returns trigger
language plpgsql
as $$
declare
    issue_severity text;
    issue_fact_id bigint;
    issue_detected_at timestamptz;
    decision_kind text;
    decision_fact_id bigint;
    decision_actor_kind text;
    decision_decided_at timestamptz;
begin
    select issue.severity, issue.reported_fact_id, issue.detected_at
    into issue_severity, issue_fact_id, issue_detected_at
    from audit.quality_issues as issue
    where issue.quality_issue_id = new.quality_issue_id;

    if new.actor_kind = 'SYSTEM_POLICY' and issue_severity is distinct from 'WARNING' then
        raise exception 'a system policy may resolve only WARNING issues';
    end if;

    if new.review_decision_id is not null then
        select
            decision_event.decision,
            decision_event.reported_fact_id,
            decision_event.actor_kind,
            decision_event.decided_at
        into decision_kind, decision_fact_id, decision_actor_kind, decision_decided_at
        from audit.review_decisions as decision_event
        where decision_event.review_decision_id = new.review_decision_id;

        if issue_severity is distinct from 'REVIEW'
            or decision_kind not in ('ACCEPT', 'REJECT')
            or decision_actor_kind is distinct from 'HUMAN'
            or decision_fact_id is distinct from issue_fact_id
            or decision_decided_at < issue_detected_at
        then
            raise exception
                'only a later human ACCEPT or REJECT of the same fact may settle a REVIEW issue';
        end if;
    end if;

    new.resolved_at := pg_catalog.clock_timestamp();
    return new;
end;
$$;

create trigger quality_issue_resolutions_enforce_insert
before insert on audit.quality_issue_resolutions
for each row execute function audit.enforce_quality_issue_resolution_insert();

create function audit.reject_quality_history_mutation()
returns trigger
language plpgsql
as $$
begin
    raise exception '% is append-only', tg_table_name;
end;
$$;

create trigger quality_issues_append_only
before update or delete on audit.quality_issues
for each row execute function audit.reject_quality_history_mutation();

create trigger quality_issue_resolutions_append_only
before update or delete on audit.quality_issue_resolutions
for each row execute function audit.reject_quality_history_mutation();

create view audit.open_quality_issues
with (security_invoker = true) as
select
    issue.quality_issue_id,
    issue.issue_code,
    issue.severity,
    issue.details,
    issue.detected_at,
    issue.ingestion_run_id,
    issue.source_artifact_id,
    issue.reported_fact_id,
    issue.calculation_run_id,
    issue.metric_observation_id
from audit.quality_issues as issue
where not exists (
    select 1
    from audit.quality_issue_resolutions as resolution
    where resolution.quality_issue_id = issue.quality_issue_id
);

create function audit.verify_accepted_fact_quality()
returns trigger
language plpgsql
as $$
declare
    fact_id bigint := new.reported_fact_id;
begin
    -- An older snapshot could miss an issue or decision committed while this one waited.
    if current_setting('transaction_isolation') <> 'read committed' then
        raise exception 'fact issues and review decisions require a read committed transaction';
    end if;

    if exists (
        select 1
        from audit.effective_review_decisions as review
        join audit.open_quality_issues as issue
            on issue.reported_fact_id = review.reported_fact_id
            and issue.severity in ('BLOCKER', 'REVIEW')
        where review.reported_fact_id = fact_id
          and review.decision = 'ACCEPT'
    ) then
        raise exception 'an accepted fact cannot have an open BLOCKER or REVIEW issue';
    end if;
    return null;
end;
$$;

create constraint trigger quality_issues_accepted_fact_clean
after insert on audit.quality_issues
deferrable initially deferred
for each row
when (new.reported_fact_id is not null and new.severity <> 'WARNING')
execute function audit.verify_accepted_fact_quality();

create constraint trigger review_decisions_accepted_fact_clean
after insert on audit.review_decisions
deferrable initially deferred
for each row
when (new.decision = 'ACCEPT')
execute function audit.verify_accepted_fact_quality();

create index quality_issues_fact_idx
    on audit.quality_issues (reported_fact_id)
    where reported_fact_id is not null;

create index quality_issues_metric_observation_idx
    on audit.quality_issues (metric_observation_id)
    where metric_observation_id is not null;

create index quality_issues_code_detected_idx
    on audit.quality_issues (issue_code, detected_at desc);

create index quality_issue_resolutions_decision_idx
    on audit.quality_issue_resolutions (review_decision_id)
    where review_decision_id is not null;

alter table audit.quality_issues enable row level security;
alter table audit.quality_issue_resolutions enable row level security;

revoke all privileges
on audit.quality_issues,
   audit.quality_issue_resolutions,
   audit.open_quality_issues
from public, anon, authenticated, service_role;

revoke all privileges
on sequence audit.quality_issues_quality_issue_id_seq
from public, anon, authenticated, service_role;

revoke all privileges
on function audit.enforce_quality_issue_insert(),
            audit.enforce_quality_issue_resolution_insert(),
            audit.reject_quality_history_mutation(),
            audit.verify_accepted_fact_quality()
from public, anon, authenticated, service_role;

grant select
on audit.quality_issues,
   audit.quality_issue_resolutions,
   audit.open_quality_issues
to service_role;

grant insert (
    issue_code,
    severity,
    details,
    ingestion_run_id,
    source_artifact_id,
    reported_fact_id,
    calculation_run_id,
    metric_observation_id
)
on audit.quality_issues to service_role;

grant insert (
    quality_issue_id,
    actor_kind,
    human_actor_key,
    policy_implementation_key,
    policy_implementation_version,
    policy_git_sha,
    reason,
    review_decision_id
)
on audit.quality_issue_resolutions to service_role;

grant usage
on sequence audit.quality_issues_quality_issue_id_seq
to service_role;

commit;
