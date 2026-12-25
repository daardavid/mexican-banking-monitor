begin;

set local search_path = public, extensions, pg_catalog;

create table metrics.metric_definitions (
    metric_definition_id uuid primary key default gen_random_uuid(),
    metric_code text not null,
    constraint metric_definitions_metric_code_key
        unique (metric_code),
    constraint metric_definitions_metric_code_identifier
        check (metric_code ~ '^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$')
);

create table metrics.metric_definition_versions (
    metric_definition_version_id uuid primary key default gen_random_uuid(),
    metric_definition_id uuid not null,
    definition_version integer not null,
    label text not null,
    methodology_description text not null,
    lifecycle text not null,
    implementation_key text,
    reporting_scope_rule text not null,
    reporting_scope_id uuid not null,
    frequency text not null,
    output_unit_code text not null,
    display_format text not null,
    display_decimal_places integer not null,
    rounding_mode text not null,
    calculation_decimal_places integer not null,
    input_count integer not null,
    definition_snapshot jsonb not null,
    definition_hash text not null,
    git_sha text not null,
    constraint metric_definition_versions_definition_fkey
        foreign key (metric_definition_id)
        references metrics.metric_definitions(metric_definition_id),
    constraint metric_definition_versions_scope_fkey
        foreign key (reporting_scope_id)
        references registry.reporting_scopes(reporting_scope_id),
    constraint metric_definition_versions_output_unit_fkey
        foreign key (output_unit_code)
        references registry.measurement_units(unit_code),
    constraint metric_definition_versions_definition_version_key
        unique (metric_definition_id, definition_version),
    constraint metric_definition_versions_scope_pin_key
        unique (metric_definition_version_id, reporting_scope_id),
    constraint metric_definition_versions_definition_version_positive
        check (definition_version > 0),
    constraint metric_definition_versions_label_not_blank
        check (btrim(label) <> ''),
    constraint metric_definition_versions_methodology_not_blank
        check (btrim(methodology_description) <> ''),
    constraint metric_definition_versions_lifecycle_valid
        check (lifecycle in ('draft', 'active', 'review_required', 'retired')),
    constraint metric_definition_versions_implementation_key_valid
        check (
            implementation_key is null
            or (
                char_length(implementation_key) <= 128
                and implementation_key ~ '^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$'
            )
        ),
    constraint metric_definition_versions_active_is_executable
        check (lifecycle <> 'active' or implementation_key is not null),
    constraint metric_definition_versions_scope_rule_valid
        check (reporting_scope_rule = 'exact'),
    constraint metric_definition_versions_frequency_valid
        check (frequency = 'monthly'),
    constraint metric_definition_versions_display_format_valid
        check (display_format = 'percent'),
    constraint metric_definition_versions_display_places_valid
        check (display_decimal_places between 0 and 12),
    constraint metric_definition_versions_rounding_mode_valid
        check (rounding_mode = 'ROUND_HALF_EVEN'),
    constraint metric_definition_versions_calculation_places_valid
        check (calculation_decimal_places between 0 and 18),
    constraint metric_definition_versions_input_count_positive
        check (input_count > 0),
    constraint metric_definition_versions_definition_snapshot_object
        check (jsonb_typeof(definition_snapshot) = 'object'),
    constraint metric_definition_versions_definition_hash_sha256
        check (definition_hash ~ '^[a-f0-9]{64}$'),
    constraint metric_definition_versions_git_sha_full
        check (git_sha ~ '^(?:[a-f0-9]{40}|[a-f0-9]{64})$')
);

-- The composite scope key makes "exact" structural: every input shares the version's scope.
create table metrics.metric_definition_version_inputs (
    metric_definition_version_id uuid not null,
    input_role text not null,
    canonical_concept_id uuid not null,
    reporting_scope_id uuid not null,
    constraint metric_definition_version_inputs_pkey
        primary key (metric_definition_version_id, input_role),
    constraint metric_definition_version_inputs_version_scope_fkey
        foreign key (metric_definition_version_id, reporting_scope_id)
        references metrics.metric_definition_versions (
            metric_definition_version_id,
            reporting_scope_id
        ),
    constraint metric_definition_version_inputs_concept_fkey
        foreign key (canonical_concept_id)
        references semantic.canonical_concepts(canonical_concept_id),
    constraint metric_definition_version_inputs_role_identifier
        check (input_role ~ '^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$')
);

create table metrics.calculation_runs (
    calculation_run_id uuid primary key default gen_random_uuid(),
    purpose text not null,
    parameters jsonb not null default '{}'::jsonb,
    knowledge_cutoff timestamptz not null,
    git_sha text not null,
    status text not null default 'pending',
    created_at timestamptz not null default clock_timestamp(),
    started_at timestamptz,
    completed_at timestamptz,
    observations_created_count bigint not null default 0,
    error_code text,
    error_summary text,
    constraint calculation_runs_purpose_valid
        check (purpose in ('manual', 'schedule', 'backfill', 'test')),
    constraint calculation_runs_parameters_object
        check (jsonb_typeof(parameters) = 'object'),
    constraint calculation_runs_knowledge_cutoff_finite
        check (isfinite(knowledge_cutoff)),
    constraint calculation_runs_git_sha_full
        check (git_sha ~ '^(?:[a-f0-9]{40}|[a-f0-9]{64})$'),
    constraint calculation_runs_status_valid
        check (status in ('pending', 'running', 'succeeded', 'failed', 'no_change')),
    constraint calculation_runs_timestamps_match_status
        check (
            (status = 'pending' and started_at is null and completed_at is null)
            or (
                status = 'running'
                and started_at is not null
                and completed_at is null
                and created_at <= started_at
            )
            or (
                status in ('succeeded', 'failed', 'no_change')
                and started_at is not null
                and completed_at is not null
                and created_at <= started_at
                and started_at <= completed_at
            )
        ),
    constraint calculation_runs_created_count_matches_status
        check (
            observations_created_count >= 0
            and (status = 'succeeded' or observations_created_count = 0)
        ),
    constraint calculation_runs_error_shape
        check (
            (
                status = 'failed'
                and error_code is not null
                and char_length(error_code) <= 64
                and error_code ~ '^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$'
                and error_summary is not null
                and btrim(error_summary) <> ''
                and char_length(error_summary) <= 512
                and error_summary !~ '[[:cntrl:]]'
            )
            or (status <> 'failed' and error_code is null and error_summary is null)
        )
);

create table metrics.metric_observations (
    metric_observation_id bigint generated always as identity primary key,
    metric_definition_version_id uuid not null,
    reporting_scope_id uuid not null,
    institution_id uuid not null,
    period_end date not null,
    metric_value numeric not null,
    comparability text not null,
    input_set_hash text not null,
    calculation_run_id uuid not null,
    calculated_at timestamptz not null default clock_timestamp(),
    predecessor_metric_observation_id bigint,
    constraint metric_observations_version_scope_fkey
        foreign key (metric_definition_version_id, reporting_scope_id)
        references metrics.metric_definition_versions (
            metric_definition_version_id,
            reporting_scope_id
        ),
    constraint metric_observations_institution_fkey
        foreign key (institution_id)
        references registry.institutions(institution_id),
    constraint metric_observations_run_fkey
        foreign key (calculation_run_id)
        references metrics.calculation_runs(calculation_run_id),
    constraint metric_observations_identity_key
        unique (metric_definition_version_id, institution_id, period_end, input_set_hash),
    constraint metric_observations_series_pin_key
        unique (
            metric_observation_id,
            metric_definition_version_id,
            institution_id,
            period_end
        ),
    constraint metric_observations_predecessor_fkey
        foreign key (
            predecessor_metric_observation_id,
            metric_definition_version_id,
            institution_id,
            period_end
        )
        references metrics.metric_observations (
            metric_observation_id,
            metric_definition_version_id,
            institution_id,
            period_end
        ),
    constraint metric_observations_predecessor_is_earlier
        check (
            predecessor_metric_observation_id is null
            or predecessor_metric_observation_id < metric_observation_id
        ),
    constraint metric_observations_period_is_month_end
        check (extract(day from period_end + 1) = 1),
    -- The domain of numeric(38,18), checked instead of typed so that excess digits are refused.
    constraint metric_observations_value_domain
        check (
            metric_value <> 'NaN'::numeric
            and metric_value <> 'Infinity'::numeric
            and metric_value <> '-Infinity'::numeric
            and scale(metric_value) <= 18
            and abs(metric_value) < 100000000000000000000
        ),
    constraint metric_observations_comparability_valid
        check (comparability in ('EXACT', 'HARMONIZED', 'PROXY')),
    constraint metric_observations_input_set_hash_sha256
        check (input_set_hash ~ '^[a-f0-9]{64}$')
);

create table metrics.metric_observation_inputs (
    metric_observation_id bigint not null,
    input_role text not null,
    input_ordinal integer not null default 1,
    reported_fact_id bigint not null,
    concept_mapping_version_id uuid not null,
    constraint metric_observation_inputs_pkey
        primary key (metric_observation_id, input_role, input_ordinal),
    constraint metric_observation_inputs_observation_fkey
        foreign key (metric_observation_id)
        references metrics.metric_observations(metric_observation_id),
    constraint metric_observation_inputs_fact_fkey
        foreign key (reported_fact_id)
        references reported.reported_facts(reported_fact_id),
    constraint metric_observation_inputs_mapping_version_fkey
        foreign key (concept_mapping_version_id)
        references semantic.concept_mapping_versions(concept_mapping_version_id),
    constraint metric_observation_inputs_ordinal_positive
        check (input_ordinal > 0)
);

create function metrics.verify_metric_definition_inputs()
returns trigger
language plpgsql
as $$
begin
    if not exists (
        select 1
        from metrics.metric_definition_versions as definition
        where definition.metric_definition_version_id = new.metric_definition_version_id
            and definition.input_count = (
                select count(*)
                from metrics.metric_definition_version_inputs as declared
                where declared.metric_definition_version_id
                    = definition.metric_definition_version_id
            )
    ) then
        raise exception 'metric definition version must store exactly its declared input_count';
    end if;
    return null;
end;
$$;

create constraint trigger metric_definition_versions_inputs_complete
after insert on metrics.metric_definition_versions
deferrable initially deferred
for each row execute function metrics.verify_metric_definition_inputs();

create constraint trigger metric_definition_version_inputs_complete
after insert on metrics.metric_definition_version_inputs
deferrable initially deferred
for each row execute function metrics.verify_metric_definition_inputs();

create function metrics.enforce_calculation_run_lifecycle()
returns trigger
language plpgsql
as $$
begin
    if tg_op = 'INSERT' then
        if new.status <> 'pending'
            or new.started_at is not null
            or new.completed_at is not null
            or new.observations_created_count <> 0
            or new.error_code is not null
            or new.error_summary is not null
        then
            raise exception 'calculation run must be inserted in canonical pending state';
        end if;
        new.created_at := pg_catalog.clock_timestamp();
        if new.knowledge_cutoff > new.created_at then
            raise exception 'calculation run cannot know the future';
        end if;
        return new;
    end if;

    if old.status in ('succeeded', 'failed', 'no_change') then
        raise exception 'terminal calculation run is immutable';
    end if;

    if row(
        new.calculation_run_id,
        new.purpose,
        new.parameters,
        new.knowledge_cutoff,
        new.git_sha,
        new.created_at
    ) is distinct from row(
        old.calculation_run_id,
        old.purpose,
        old.parameters,
        old.knowledge_cutoff,
        old.git_sha,
        old.created_at
    ) then
        raise exception 'calculation run creation fields are immutable';
    end if;

    if old.status = 'pending' and new.status = 'running' then
        new.started_at := pg_catalog.clock_timestamp();
        new.completed_at := null;
        new.observations_created_count := 0;
        return new;
    end if;

    if old.status = 'running' and new.status in ('succeeded', 'failed', 'no_change') then
        -- An older snapshot could miss observations committed while this update waited.
        if current_setting('transaction_isolation') <> 'read committed' then
            raise exception 'calculation run must finish in a read committed transaction';
        end if;
        new.started_at := old.started_at;
        new.completed_at := pg_catalog.clock_timestamp();
        select count(*)
        into new.observations_created_count
        from metrics.metric_observations as observation
        where observation.calculation_run_id = old.calculation_run_id;
        return new;
    end if;

    raise exception 'invalid calculation run status transition';
end;
$$;

create trigger calculation_runs_lifecycle
before insert or update on metrics.calculation_runs
for each row execute function metrics.enforce_calculation_run_lifecycle();

create function metrics.enforce_metric_observation_insert()
returns trigger
language plpgsql
as $$
declare
    run_status text;
    definition_lifecycle text;
    decimal_places integer;
begin
    select run.status
    into run_status
    from metrics.calculation_runs as run
    where run.calculation_run_id = new.calculation_run_id
    for update;

    if run_status is distinct from 'running' then
        raise exception 'metric observation requires a running calculation run';
    end if;

    select definition.lifecycle, definition.calculation_decimal_places
    into definition_lifecycle, decimal_places
    from metrics.metric_definition_versions as definition
    where definition.metric_definition_version_id = new.metric_definition_version_id;

    if definition_lifecycle is distinct from 'active' then
        raise exception 'metric observation requires an active metric definition version';
    end if;

    if scale(new.metric_value) > decimal_places then
        raise exception 'metric value has more decimal places than its definition declares';
    end if;

    new.calculated_at := pg_catalog.clock_timestamp();
    return new;
end;
$$;

create trigger metric_observations_insert_guard
before insert on metrics.metric_observations
for each row execute function metrics.enforce_metric_observation_insert();

create function metrics.enforce_metric_observation_input_insert()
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
            and fact.period_end = observation.period_end
            and fact.reporting_scope_id = declared.reporting_scope_id
            and fact.dimensions = '{}'::jsonb
        join registry.regulatory_registrations as registration
            on registration.regulatory_registration_id = fact.regulatory_registration_id
            and registration.institution_id = observation.institution_id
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

create trigger metric_observation_inputs_insert_guard
before insert on metrics.metric_observation_inputs
for each row execute function metrics.enforce_metric_observation_input_insert();

create function metrics.verify_metric_observation_inputs()
returns trigger
language plpgsql
as $$
declare
    observation metrics.metric_observations%rowtype;
    declared_roles integer;
    stored_inputs bigint;
    stored_hash text;
    stored_comparability text;
begin
    select candidate.*
    into observation
    from metrics.metric_observations as candidate
    where candidate.metric_observation_id = new.metric_observation_id;

    select definition.input_count
    into declared_roles
    from metrics.metric_definition_versions as definition
    where definition.metric_definition_version_id = observation.metric_definition_version_id;

    select
        count(*),
        encode(
            sha256(
                convert_to(
                    string_agg(
                        input.input_role
                            || ':' || input.input_ordinal
                            || ':' || input.reported_fact_id
                            || ':' || input.concept_mapping_version_id,
                        E'\n'
                        order by input.input_role collate "C", input.input_ordinal
                    ),
                    'UTF8'
                )
            ),
            'hex'
        ),
        case
            when bool_or(mapping_version.comparability = 'PROXY') then 'PROXY'
            when bool_or(mapping_version.comparability = 'HARMONIZED') then 'HARMONIZED'
            else 'EXACT'
        end
    into stored_inputs, stored_hash, stored_comparability
    from metrics.metric_observation_inputs as input
    join semantic.concept_mapping_versions as mapping_version
        on mapping_version.concept_mapping_version_id = input.concept_mapping_version_id
    where input.metric_observation_id = new.metric_observation_id;

    -- Input roles are already restricted to declared ones, so equal counts mean one per role
    -- as long as every ordinal is 1.
    if stored_inputs = 0
        or stored_inputs <> declared_roles
        or exists (
            select 1
            from metrics.metric_observation_inputs as input
            where input.metric_observation_id = new.metric_observation_id
                and input.input_ordinal <> 1
        )
    then
        raise exception 'metric observation must store exactly one input per declared role';
    end if;

    if stored_hash <> observation.input_set_hash then
        raise exception 'metric observation input_set_hash does not match its stored inputs';
    end if;

    if stored_comparability <> observation.comparability then
        raise exception 'metric observation must carry its weakest input comparability';
    end if;

    return null;
end;
$$;

create constraint trigger metric_observations_inputs_complete
after insert on metrics.metric_observations
deferrable initially deferred
for each row execute function metrics.verify_metric_observation_inputs();

create constraint trigger metric_observation_inputs_complete
after insert on metrics.metric_observation_inputs
deferrable initially deferred
for each row execute function metrics.verify_metric_observation_inputs();

create function metrics.reject_metric_mutation()
returns trigger
language plpgsql
as $$
begin
    raise exception '% is append-only', tg_table_name;
end;
$$;

create trigger metric_definitions_append_only
before update or delete on metrics.metric_definitions
for each row execute function metrics.reject_metric_mutation();

create trigger metric_definition_versions_append_only
before update or delete on metrics.metric_definition_versions
for each row execute function metrics.reject_metric_mutation();

create trigger metric_definition_version_inputs_append_only
before update or delete on metrics.metric_definition_version_inputs
for each row execute function metrics.reject_metric_mutation();

create trigger metric_observations_append_only
before update or delete on metrics.metric_observations
for each row execute function metrics.reject_metric_mutation();

create trigger metric_observation_inputs_append_only
before update or delete on metrics.metric_observation_inputs
for each row execute function metrics.reject_metric_mutation();

create index calculation_runs_status_created_idx
    on metrics.calculation_runs (status, created_at desc);

create index metric_observations_series_idx
    on metrics.metric_observations (institution_id, period_end, metric_definition_version_id);

create index metric_observations_run_idx
    on metrics.metric_observations (calculation_run_id);

create index metric_observation_inputs_fact_idx
    on metrics.metric_observation_inputs (reported_fact_id);

alter table metrics.metric_definitions enable row level security;
alter table metrics.metric_definition_versions enable row level security;
alter table metrics.metric_definition_version_inputs enable row level security;
alter table metrics.calculation_runs enable row level security;
alter table metrics.metric_observations enable row level security;
alter table metrics.metric_observation_inputs enable row level security;

revoke all privileges
on metrics.metric_definitions,
   metrics.metric_definition_versions,
   metrics.metric_definition_version_inputs,
   metrics.calculation_runs,
   metrics.metric_observations,
   metrics.metric_observation_inputs
from public, anon, authenticated, service_role;

revoke all privileges
on sequence metrics.metric_observations_metric_observation_id_seq
from public, anon, authenticated, service_role;

revoke all privileges
on function metrics.verify_metric_definition_inputs(),
            metrics.enforce_calculation_run_lifecycle(),
            metrics.enforce_metric_observation_insert(),
            metrics.enforce_metric_observation_input_insert(),
            metrics.verify_metric_observation_inputs(),
            metrics.reject_metric_mutation()
from public, anon, authenticated, service_role;

grant select
on metrics.metric_definitions,
   metrics.metric_definition_versions,
   metrics.metric_definition_version_inputs,
   metrics.calculation_runs,
   metrics.metric_observations,
   metrics.metric_observation_inputs
to service_role;

grant insert (purpose, parameters, knowledge_cutoff, git_sha)
on metrics.calculation_runs to service_role;

grant update (status, error_code, error_summary)
on metrics.calculation_runs to service_role;

grant insert (
    metric_definition_version_id,
    reporting_scope_id,
    institution_id,
    period_end,
    metric_value,
    comparability,
    input_set_hash,
    calculation_run_id,
    predecessor_metric_observation_id
)
on metrics.metric_observations to service_role;

grant insert (
    metric_observation_id,
    input_role,
    input_ordinal,
    reported_fact_id,
    concept_mapping_version_id
)
on metrics.metric_observation_inputs to service_role;

grant usage
on sequence metrics.metric_observations_metric_observation_id_seq
to service_role;

commit;
