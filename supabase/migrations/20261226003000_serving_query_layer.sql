begin;

set local search_path = public, extensions, pg_catalog;

-- The v1 views compare every accepted fact with every other one, and a production view cannot be
-- replaced. The v2 views return the same rows in time proportional to the number of facts.
create view serving.current_publishable_facts_v2
with (security_invoker = true) as
with accepted as (
    select
        review.reported_fact_id,
        root_fact.reported_fact_id as lineage_root_reported_fact_id,
        review.review_decision_id as effective_review_decision_id,
        review.decision as effective_decision,
        review.decided_at as effective_decided_at
    from audit.effective_review_decisions as review
    join serving.reported_fact_revision_ancestry as root_link
        on root_link.reported_fact_id = review.reported_fact_id
    join reported.reported_facts as root_fact
        on root_fact.reported_fact_id = root_link.ancestor_reported_fact_id
        and root_fact.predecessor_reported_fact_id is null
    where review.decision = 'ACCEPT'
),
superseded as (
    select distinct link.ancestor_reported_fact_id as reported_fact_id
    from accepted
    join serving.reported_fact_revision_ancestry as link
        on link.reported_fact_id = accepted.reported_fact_id
        and link.generations > 0
),
frontier as (
    select
        accepted.reported_fact_id,
        accepted.lineage_root_reported_fact_id,
        accepted.effective_review_decision_id,
        accepted.effective_decision,
        accepted.effective_decided_at,
        count(*) over (
            partition by accepted.lineage_root_reported_fact_id
        ) as lineage_frontier_count
    from accepted
    where not exists (
        select 1
        from superseded
        where superseded.reported_fact_id = accepted.reported_fact_id
    )
)
select
    frontier.lineage_root_reported_fact_id,
    fact.reported_fact_id,
    fact.regulatory_registration_id,
    fact.regulator_id,
    fact.regulatory_concept_id,
    fact.source_id,
    fact.reporting_scope_id,
    fact.source_artifact_id,
    fact.source_release_id,
    fact.ingestion_run_id,
    fact.source_definition_version,
    fact.parser_implementation_key,
    fact.parser_implementation_version,
    fact.identity_definition_hash,
    fact.period_kind,
    fact.period_start,
    fact.period_end,
    fact.unit_code,
    fact.dimensions,
    fact.raw_value,
    fact.parsed_value,
    fact.raw_label,
    fact.locator_kind,
    fact.source_locator,
    fact.locator_hash,
    fact.fact_key_hash,
    fact.first_observed_at,
    fact.predecessor_reported_fact_id,
    fact.supersession_reason,
    frontier.effective_review_decision_id,
    frontier.effective_decision,
    frontier.effective_decided_at
from frontier
join reported.reported_facts as fact
    on fact.reported_fact_id = frontier.reported_fact_id
where frontier.lineage_frontier_count = 1;

create view semantic.canonical_observations_v2
with (security_invoker = true) as
select
    publishable.lineage_root_reported_fact_id,
    publishable.reported_fact_id,
    registration.institution_id,
    publishable.regulatory_registration_id,
    publishable.regulatory_concept_id,
    publishable.reporting_scope_id,
    canonical_concept.canonical_concept_id,
    canonical_concept.concept_code,
    canonical_version.canonical_concept_version_id,
    canonical_version.definition_version as canonical_definition_version,
    mapping.concept_mapping_id,
    mapping_version.concept_mapping_version_id,
    mapping_version.definition_version as mapping_definition_version,
    mapping_version.comparability,
    canonical_concept.data_nature,
    canonical_concept.period_kind,
    publishable.period_start,
    publishable.period_end,
    publishable.period_end as economic_date,
    canonical_concept.canonical_unit_code,
    publishable.parsed_value as canonical_value
from serving.current_publishable_facts_v2 as publishable
join registry.regulatory_registrations as registration
    on registration.regulatory_registration_id = publishable.regulatory_registration_id
    and registration.validity @> publishable.period_end
join registry.regulatory_concepts as regulatory_concept
    on regulatory_concept.regulatory_concept_id = publishable.regulatory_concept_id
    and regulatory_concept.lifecycle = 'active'
    and regulatory_concept.valid_from <= publishable.period_end
    and (
        regulatory_concept.valid_to is null
        or publishable.period_end <= regulatory_concept.valid_to
    )
join semantic.concept_mappings as mapping
    on mapping.regulatory_concept_id = publishable.regulatory_concept_id
    and mapping.reporting_scope_id = publishable.reporting_scope_id
join semantic.concept_mapping_versions as mapping_version
    on mapping_version.concept_mapping_id = mapping.concept_mapping_id
    and mapping_version.validity @> publishable.period_end
    and not exists (
        select 1
        from semantic.concept_mapping_versions as higher_mapping_version
        where higher_mapping_version.concept_mapping_id = mapping_version.concept_mapping_id
            and higher_mapping_version.validity @> publishable.period_end
            and higher_mapping_version.definition_version
                > mapping_version.definition_version
    )
    and mapping_version.lifecycle = 'active'
    and mapping_version.comparability in ('EXACT', 'HARMONIZED', 'PROXY')
    and mapping_version.transformation_key is null
join semantic.canonical_concept_versions as canonical_version
    on canonical_version.canonical_concept_version_id
        = mapping_version.canonical_concept_version_id
    and not exists (
        select 1
        from semantic.canonical_concept_versions as higher_canonical_version
        where higher_canonical_version.canonical_concept_id
                = canonical_version.canonical_concept_id
            and higher_canonical_version.definition_version
                > canonical_version.definition_version
    )
    and canonical_version.lifecycle = 'active'
join semantic.canonical_concept_version_scopes as canonical_scope
    on canonical_scope.canonical_concept_version_id
        = canonical_version.canonical_concept_version_id
    and canonical_scope.reporting_scope_id = publishable.reporting_scope_id
join semantic.canonical_concepts as canonical_concept
    on canonical_concept.canonical_concept_id = canonical_version.canonical_concept_id
    and canonical_concept.canonical_concept_id = mapping.canonical_concept_id
    and publishable.period_kind = canonical_concept.period_kind
    and publishable.unit_code = canonical_concept.canonical_unit_code
where publishable.dimensions = '{}'::jsonb;

-- A stored value is current while its definition is the latest one (only active definitions have
-- values), each of its inputs is the only canonical observation of its role, and no serious issue is open on it.
create view serving.current_metric_observations
with (security_invoker = true) as
with latest_definition as (
    select distinct on (definition.metric_definition_id)
        definition.metric_definition_version_id,
        definition.input_count
    from metrics.metric_definition_versions as definition
    order by definition.metric_definition_id, definition.definition_version desc
),
canonical as (
    select
        candidate.reported_fact_id,
        candidate.concept_mapping_version_id,
        candidate.canonical_concept_id,
        candidate.reporting_scope_id,
        candidate.institution_id,
        candidate.period_end,
        count(*) over (
            partition by
                candidate.canonical_concept_id,
                candidate.reporting_scope_id,
                candidate.institution_id,
                candidate.period_end
        ) as candidate_count
    from semantic.canonical_observations_v2 as candidate
),
confirmed as (
    select
        input.metric_observation_id,
        count(*) as input_count
    from canonical
    join metrics.metric_observation_inputs as input
        on input.reported_fact_id = canonical.reported_fact_id
        and input.concept_mapping_version_id = canonical.concept_mapping_version_id
    join metrics.metric_observations as observation
        on observation.metric_observation_id = input.metric_observation_id
        and observation.institution_id = canonical.institution_id
        and observation.period_end = canonical.period_end
    join metrics.metric_definition_version_inputs as declared
        on declared.metric_definition_version_id = observation.metric_definition_version_id
        and declared.input_role = input.input_role
        and declared.canonical_concept_id = canonical.canonical_concept_id
        and declared.reporting_scope_id = canonical.reporting_scope_id
    where canonical.candidate_count = 1
    group by input.metric_observation_id
)
select
    observation.metric_observation_id,
    observation.metric_definition_version_id,
    observation.reporting_scope_id,
    observation.institution_id,
    observation.period_end,
    observation.metric_value,
    observation.comparability,
    observation.input_set_hash,
    observation.calculation_run_id,
    observation.calculated_at
from metrics.metric_observations as observation
join latest_definition
    on latest_definition.metric_definition_version_id = observation.metric_definition_version_id
join confirmed
    on confirmed.metric_observation_id = observation.metric_observation_id
    and confirmed.input_count = latest_definition.input_count
where not exists (
    select 1
    from audit.open_quality_issues as issue
    where issue.metric_observation_id = observation.metric_observation_id
        and issue.severity in ('BLOCKER', 'REVIEW')
);

-- The exact content of the public table, except for the publication time.
create view serving.publishable_bank_metrics_v1
with (security_invoker = true) as
with latest_institution as (
    select distinct on (definition.institution_id)
        definition.institution_id,
        definition.canonical_label,
        definition.lifecycle
    from registry.institution_definition_versions as definition
    order by definition.institution_id, definition.definition_version desc
),
latest_scope as (
    select distinct on (definition.reporting_scope_id)
        definition.reporting_scope_id,
        definition.label,
        definition.lifecycle
    from registry.reporting_scope_versions as definition
    order by definition.reporting_scope_id, definition.definition_version desc
),
lineage as (
    select
        input.metric_observation_id,
        jsonb_agg(
            jsonb_build_object(
                'role', input.input_role,
                'concept_code', concept.concept_code,
                -- Text keeps every digit; many clients round JSON numbers.
                'value', fact.parsed_value::text,
                'unit_code', fact.unit_code,
                'comparability', mapping_version.comparability,
                'mapping_version', mapping_version.definition_version,
                'reported_fact_id', fact.reported_fact_id,
                'accepted_by', decision.actor_kind,
                'accepted_at', decision.decided_at,
                'registration_code', registration.registration_code,
                'source_concept_code', source_concept.external_code,
                'source_code', source.source_code,
                'source_url', artifact.original_url,
                'source_sha256', artifact.sha256,
                'source_first_observed_at', artifact.first_observed_at,
                'source_locator', fact.source_locator
            )
            order by input.input_role collate "C", input.input_ordinal
        ) as inputs
    from metrics.metric_observation_inputs as input
    join reported.reported_facts as fact
        on fact.reported_fact_id = input.reported_fact_id
    join audit.effective_review_decisions as effective
        on effective.reported_fact_id = fact.reported_fact_id
    join audit.review_decisions as decision
        on decision.review_decision_id = effective.review_decision_id
    join semantic.concept_mapping_versions as mapping_version
        on mapping_version.concept_mapping_version_id = input.concept_mapping_version_id
    join semantic.concept_mappings as mapping
        on mapping.concept_mapping_id = mapping_version.concept_mapping_id
    join semantic.canonical_concepts as concept
        on concept.canonical_concept_id = mapping.canonical_concept_id
    join registry.regulatory_registrations as registration
        on registration.regulatory_registration_id = fact.regulatory_registration_id
    join registry.regulatory_concepts as source_concept
        on source_concept.regulatory_concept_id = fact.regulatory_concept_id
    join evidence.sources as source
        on source.source_id = fact.source_id
    join evidence.source_artifacts as artifact
        on artifact.source_artifact_id = fact.source_artifact_id
    group by input.metric_observation_id
)
select
    metric.metric_code,
    institution.institution_code,
    observation.period_end,
    observation.metric_observation_id,
    definition.definition_version as metric_definition_version,
    definition.label as metric_label,
    definition.methodology_description,
    latest_institution.canonical_label as institution_label,
    scope.scope_code as reporting_scope_code,
    latest_scope.label as reporting_scope_label,
    observation.metric_value,
    definition.output_unit_code,
    definition.display_format,
    definition.display_decimal_places,
    observation.comparability,
    lineage.inputs,
    observation.calculated_at
from serving.current_metric_observations as observation
join metrics.metric_definition_versions as definition
    on definition.metric_definition_version_id = observation.metric_definition_version_id
join metrics.metric_definitions as metric
    on metric.metric_definition_id = definition.metric_definition_id
join registry.institutions as institution
    on institution.institution_id = observation.institution_id
join latest_institution
    on latest_institution.institution_id = observation.institution_id
    and latest_institution.lifecycle = 'active'
join registry.reporting_scopes as scope
    on scope.reporting_scope_id = observation.reporting_scope_id
join latest_scope
    on latest_scope.reporting_scope_id = observation.reporting_scope_id
    and latest_scope.lifecycle = 'active'
join lineage
    on lineage.metric_observation_id = observation.metric_observation_id;

-- A rebuildable copy, never an authority. Readers never see the internal schemas.
create table public.regulatory_bank_metrics_v1 (
    metric_code text not null,
    institution_code text not null,
    period_end date not null,
    metric_observation_id bigint not null,
    metric_definition_version integer not null,
    metric_label text not null,
    methodology_description text not null,
    institution_label text not null,
    reporting_scope_code text not null,
    reporting_scope_label text not null,
    metric_value numeric not null,
    output_unit_code text not null,
    display_format text not null,
    display_decimal_places integer not null,
    comparability text not null,
    inputs jsonb not null,
    calculated_at timestamptz not null,
    published_at timestamptz not null default pg_catalog.clock_timestamp(),
    constraint regulatory_bank_metrics_v1_pkey
        primary key (metric_code, institution_code, period_end),
    constraint regulatory_bank_metrics_v1_observation_key
        unique (metric_observation_id),
    constraint regulatory_bank_metrics_v1_observation_fkey
        foreign key (metric_observation_id)
        references metrics.metric_observations (metric_observation_id),
    constraint regulatory_bank_metrics_v1_comparability_valid
        check (comparability in ('EXACT', 'HARMONIZED', 'PROXY')),
    constraint regulatory_bank_metrics_v1_inputs_array
        check (jsonb_typeof(inputs) = 'array')
);

create index regulatory_bank_metrics_v1_period_idx
    on public.regulatory_bank_metrics_v1 (period_end, metric_code);

-- Publishing holds this lock exclusively. Without it, a revocation that commits during a
-- publication would not see the row it has to withdraw.
create function serving.lock_public_metrics_for_withdrawal()
returns void
language plpgsql
as $$
begin
    if current_setting('transaction_isolation') <> 'read committed' then
        raise exception 'withdrawing public metrics requires a read committed transaction';
    end if;
    perform pg_catalog.pg_advisory_xact_lock_shared(
        pg_catalog.hashtextextended('mbm.public_metrics', 0)
    );
end;
$$;

create function serving.withdraw_metrics_after_review_decision()
returns trigger
language plpgsql
as $$
declare
    candidates bigint[];
begin
    perform serving.lock_public_metrics_for_withdrawal();

    if new.decision <> 'ACCEPT' then
        delete from public.regulatory_bank_metrics_v1 as published
        using metrics.metric_observation_inputs as input
        where input.metric_observation_id = published.metric_observation_id
            and input.reported_fact_id = new.reported_fact_id;
        return null;
    end if;

    -- An accepted fact can displace any version of its own chain, even one of another month,
    -- concept, or institution. It can also make another chain ambiguous.
    with recursive ancestor (reported_fact_id, predecessor_reported_fact_id) as (
        select fact.reported_fact_id, fact.predecessor_reported_fact_id
        from reported.reported_facts as fact
        where fact.reported_fact_id = new.reported_fact_id
        union all
        select fact.reported_fact_id, fact.predecessor_reported_fact_id
        from ancestor
        join reported.reported_facts as fact
            on fact.reported_fact_id = ancestor.predecessor_reported_fact_id
    ),
    chain (reported_fact_id) as (
        select ancestor.reported_fact_id
        from ancestor
        where ancestor.predecessor_reported_fact_id is null
        union all
        select fact.reported_fact_id
        from chain
        join reported.reported_facts as fact
            on fact.predecessor_reported_fact_id = chain.reported_fact_id
    ),
    affected as (
        select published.metric_observation_id
        from chain
        join metrics.metric_observation_inputs as input
            on input.reported_fact_id = chain.reported_fact_id
        join public.regulatory_bank_metrics_v1 as published
            on published.metric_observation_id = input.metric_observation_id
        union
        select published.metric_observation_id
        from reported.reported_facts as fact
        join registry.regulatory_registrations as registration
            on registration.regulatory_registration_id = fact.regulatory_registration_id
        join semantic.concept_mappings as mapping
            on mapping.regulatory_concept_id = fact.regulatory_concept_id
            and mapping.reporting_scope_id = fact.reporting_scope_id
        join metrics.metric_definition_version_inputs as declared
            on declared.canonical_concept_id = mapping.canonical_concept_id
            and declared.reporting_scope_id = mapping.reporting_scope_id
        join metrics.metric_observations as observation
            on observation.metric_definition_version_id = declared.metric_definition_version_id
            and observation.institution_id = registration.institution_id
            and observation.period_end = fact.period_end
        join public.regulatory_bank_metrics_v1 as published
            on published.metric_observation_id = observation.metric_observation_id
        where fact.reported_fact_id = new.reported_fact_id
    )
    select array_agg(affected.metric_observation_id)
    into candidates
    from affected;

    -- Reading what is current costs more than the search above, and most facts affect nothing.
    if candidates is not null then
        delete from public.regulatory_bank_metrics_v1 as published
        where published.metric_observation_id = any (candidates)
            and not exists (
                select 1
                from serving.current_metric_observations as observation
                where observation.metric_observation_id = published.metric_observation_id
            );
    end if;
    return null;
end;
$$;

create trigger review_decisions_withdraw_public_metrics
after insert on audit.review_decisions
for each row
execute function serving.withdraw_metrics_after_review_decision();

create function serving.withdraw_metric_after_quality_issue()
returns trigger
language plpgsql
as $$
begin
    perform serving.lock_public_metrics_for_withdrawal();
    delete from public.regulatory_bank_metrics_v1 as published
    where published.metric_observation_id = new.metric_observation_id;
    return null;
end;
$$;

create trigger quality_issues_withdraw_public_metric
after insert on audit.quality_issues
for each row
when (new.metric_observation_id is not null and new.severity <> 'WARNING')
execute function serving.withdraw_metric_after_quality_issue();

alter table public.regulatory_bank_metrics_v1 enable row level security;

create policy regulatory_bank_metrics_v1_public_read
on public.regulatory_bank_metrics_v1
for select
to anon, authenticated
using (true);

revoke all privileges
on public.regulatory_bank_metrics_v1,
   serving.current_publishable_facts_v2,
   semantic.canonical_observations_v2,
   serving.current_metric_observations,
   serving.publishable_bank_metrics_v1
from public, anon, authenticated, service_role;

revoke all privileges
on function serving.lock_public_metrics_for_withdrawal(),
            serving.withdraw_metrics_after_review_decision(),
            serving.withdraw_metric_after_quality_issue()
from public, anon, authenticated, service_role;

grant select
on public.regulatory_bank_metrics_v1
to anon, authenticated;

-- No update: a changed row is replaced, so published_at always dates its content.
grant select, insert, delete
on public.regulatory_bank_metrics_v1
to service_role;

grant select
on serving.current_publishable_facts_v2,
   semantic.canonical_observations_v2,
   serving.current_metric_observations,
   serving.publishable_bank_metrics_v1
to service_role;

grant execute
on function serving.lock_public_metrics_for_withdrawal()
to service_role;

commit;
