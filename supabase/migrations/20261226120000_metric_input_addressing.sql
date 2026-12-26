begin;

set local search_path = public, extensions, pg_catalog;

-- An input can address a fixed institution (such as a published system total) and a month end
-- earlier than the observation month. Defaults preserve every existing single-bank metric.
alter table metrics.metric_definition_version_inputs
    add column institution_id uuid,
    add column period_offset_months integer not null default 0,
    add constraint metric_definition_version_inputs_institution_fkey
        foreign key (institution_id)
        references registry.institutions(institution_id),
    add constraint metric_definition_version_inputs_period_offset_valid
        check (period_offset_months between 0 and 120);

create or replace function metrics.enforce_metric_observation_input_insert()
returns trigger
language plpgsql
as $$
begin
    if not exists (
        select 1
        from metrics.metric_observations as observation
        join metrics.metric_definition_version_inputs as declared
            on declared.metric_definition_version_id = observation.metric_definition_version_id
            and declared.input_role = new.input_role
        join reported.reported_facts as fact
            on fact.reported_fact_id = new.reported_fact_id
            and fact.period_end = (
                (observation.period_end + 1)
                - pg_catalog.make_interval(months => declared.period_offset_months)
            )::date - 1
            and fact.reporting_scope_id = declared.reporting_scope_id
            and fact.dimensions = '{}'::jsonb
        join registry.regulatory_registrations as registration
            on registration.regulatory_registration_id = fact.regulatory_registration_id
            and registration.institution_id = coalesce(
                declared.institution_id,
                observation.institution_id
            )
        join semantic.concept_mapping_versions as mapping_version
            on mapping_version.concept_mapping_version_id = new.concept_mapping_version_id
            and mapping_version.validity @> fact.period_end
            and mapping_version.lifecycle = 'active'
            and mapping_version.comparability <> 'NOT_COMPARABLE'
            and mapping_version.transformation_key is null
        join semantic.concept_mappings as mapping
            on mapping.concept_mapping_id = mapping_version.concept_mapping_id
            and mapping.regulatory_concept_id = fact.regulatory_concept_id
            and mapping.reporting_scope_id = fact.reporting_scope_id
            and mapping.canonical_concept_id = declared.canonical_concept_id
        join semantic.canonical_concepts as concept
            on concept.canonical_concept_id = mapping.canonical_concept_id
            and concept.canonical_unit_code = fact.unit_code
            and concept.period_kind = fact.period_kind
        where observation.metric_observation_id = new.metric_observation_id
    ) then
        raise exception 'metric input does not match the declared input contract';
    end if;
    return new;
end;
$$;

-- A production view cannot be replaced. v2 resolves each declared input's institution and month
-- once per observation so the join against canonical observations stays an equality join.
create view serving.current_metric_observations_v2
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
expected_inputs as (
    select
        observation.metric_observation_id,
        declared.input_role,
        declared.canonical_concept_id,
        declared.reporting_scope_id,
        coalesce(declared.institution_id, observation.institution_id) as expected_institution_id,
        (
            (observation.period_end + 1)
            - pg_catalog.make_interval(months => declared.period_offset_months)
        )::date - 1 as expected_period_end
    from metrics.metric_observations as observation
    join latest_definition
        on latest_definition.metric_definition_version_id = observation.metric_definition_version_id
    join metrics.metric_definition_version_inputs as declared
        on declared.metric_definition_version_id = observation.metric_definition_version_id
),
confirmed as (
    select
        expected.metric_observation_id,
        count(*) as input_count
    from expected_inputs as expected
    join metrics.metric_observation_inputs as input
        on input.metric_observation_id = expected.metric_observation_id
        and input.input_role = expected.input_role
    join canonical
        on canonical.reported_fact_id = input.reported_fact_id
        and canonical.concept_mapping_version_id = input.concept_mapping_version_id
        and canonical.canonical_concept_id = expected.canonical_concept_id
        and canonical.reporting_scope_id = expected.reporting_scope_id
        and canonical.institution_id = expected.expected_institution_id
        and canonical.period_end = expected.expected_period_end
    where canonical.candidate_count = 1
    group by expected.metric_observation_id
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

-- Same public columns as v1, using v2 currency and recording each input's institution and month.
create view serving.publishable_bank_metrics_v2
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
-- Materialized: without statistics, the planner can repeat an inlined aggregate for every row.
lineage as materialized (
    select
        input.metric_observation_id,
        jsonb_agg(
            jsonb_build_object(
                'role', input.input_role,
                'concept_code', concept.concept_code,
                'institution_code', fact_institution.institution_code,
                'period_end', fact.period_end,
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
    join registry.institutions as fact_institution
        on fact_institution.institution_id = registration.institution_id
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
from serving.current_metric_observations_v2 as observation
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

create or replace function serving.withdraw_metrics_after_review_decision()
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
    -- concept, or institution. It can also make another chain ambiguous for any metric whose
    -- declared institution and period offset address this fact.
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
            and (
                declared.institution_id = registration.institution_id
                or (
                    declared.institution_id is null
                    and observation.institution_id = registration.institution_id
                )
            )
            and observation.period_end = (
                (fact.period_end + 1)
                + pg_catalog.make_interval(months => declared.period_offset_months)
            )::date - 1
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
                from serving.current_metric_observations_v2 as observation
                where observation.metric_observation_id = published.metric_observation_id
            );
    end if;
    return null;
end;
$$;

revoke all privileges
on serving.current_metric_observations_v2,
   serving.publishable_bank_metrics_v2
from public, anon, authenticated, service_role;

revoke all privileges
on function metrics.enforce_metric_observation_input_insert(),
            serving.withdraw_metrics_after_review_decision()
from public, anon, authenticated, service_role;

grant select
on serving.current_metric_observations_v2,
   serving.publishable_bank_metrics_v2
to service_role;

commit;
