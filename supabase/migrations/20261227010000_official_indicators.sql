begin;

set local search_path = public, extensions, pg_catalog;

-- Official indicators are values that an official source already calculated. They are kept
-- separately from reported facts and the metric engine (ADR 0024).
create table reported.official_indicator_values (
    official_indicator_value_id bigint generated always as identity primary key,
    indicator_code text not null,
    subject_code text not null,
    subject_label text not null,
    period_end date not null,
    revision integer not null,
    indicator_value numeric,
    unit_code text not null,
    verification_status text not null,
    status_reason text,
    category text,
    sources jsonb not null,
    git_sha text not null,
    loaded_at timestamptz not null default now(),
    constraint official_indicator_values_key
        unique (indicator_code, subject_code, period_end, revision),
    constraint official_indicator_values_indicator_code_not_blank
        check (btrim(indicator_code) <> ''),
    constraint official_indicator_values_subject_code_not_blank
        check (btrim(subject_code) <> ''),
    constraint official_indicator_values_subject_label_not_blank
        check (btrim(subject_label) <> ''),
    constraint official_indicator_values_unit_code_not_blank
        check (btrim(unit_code) <> ''),
    constraint official_indicator_values_verification_status_not_blank
        check (btrim(verification_status) <> ''),
    constraint official_indicator_values_status_reason_not_blank
        check (status_reason is null or btrim(status_reason) <> ''),
    constraint official_indicator_values_category_not_blank
        check (category is null or btrim(category) <> ''),
    constraint official_indicator_values_revision_positive
        check (revision >= 1),
    constraint official_indicator_values_unit_code_valid
        check (unit_code in ('percent', 'MXN', 'MXN_per_UDI', 'index')),
    constraint official_indicator_values_verification_status_valid
        check (
            verification_status in (
                'verified_two_files',
                'single_file',
                'verified',
                'reported',
                'calculated',
                'not_available',
                'not_verified'
            )
        ),
    constraint official_indicator_values_value_matches_status
        check (
            (indicator_value is null)
            = (verification_status in ('not_available', 'not_verified'))
        ),
    constraint official_indicator_values_value_finite
        check (
            indicator_value is null
            or (
                indicator_value <> 'nan'::numeric
                and indicator_value <> 'infinity'::numeric
                and indicator_value <> '-infinity'::numeric
            )
        ),
    constraint official_indicator_values_sources_non_empty_array
        check (jsonb_typeof(sources) = 'array' and jsonb_array_length(sources) > 0),
    constraint official_indicator_values_git_sha_full
        check (git_sha ~ '^[a-f0-9]{40}$')
);

create function reported.reject_official_indicator_mutation()
returns trigger
language plpgsql
as $$
begin
    raise exception '% is append-only', tg_table_name;
end;
$$;

create trigger official_indicator_values_append_only
before update or delete on reported.official_indicator_values
for each row execute function reported.reject_official_indicator_mutation();

-- The public copy is rebuilt by mbm publish-official-indicators. It is not an authority.
create table public.official_indicators_v1 (
    official_indicator_value_id bigint not null,
    indicator_code text not null,
    subject_code text not null,
    subject_label text not null,
    period_end date not null,
    revision integer not null,
    indicator_value numeric,
    unit_code text not null,
    verification_status text not null,
    status_reason text,
    category text,
    sources jsonb not null,
    loaded_at timestamptz not null,
    published_at timestamptz not null default pg_catalog.clock_timestamp(),
    constraint official_indicators_v1_pkey
        primary key (indicator_code, subject_code, period_end),
    constraint official_indicators_v1_value_key
        unique (official_indicator_value_id),
    constraint official_indicators_v1_value_fkey
        foreign key (official_indicator_value_id)
        references reported.official_indicator_values (official_indicator_value_id),
    constraint official_indicators_v1_unit_code_valid
        check (unit_code in ('percent', 'MXN', 'MXN_per_UDI', 'index')),
    constraint official_indicators_v1_verification_status_valid
        check (
            verification_status in (
                'verified_two_files',
                'single_file',
                'verified',
                'reported',
                'calculated',
                'not_available',
                'not_verified'
            )
        ),
    constraint official_indicators_v1_value_matches_status
        check (
            (indicator_value is null)
            = (verification_status in ('not_available', 'not_verified'))
        ),
    constraint official_indicators_v1_value_finite
        check (
            indicator_value is null
            or (
                indicator_value <> 'nan'::numeric
                and indicator_value <> 'infinity'::numeric
                and indicator_value <> '-infinity'::numeric
            )
        ),
    constraint official_indicators_v1_sources_non_empty_array
        check (jsonb_typeof(sources) = 'array' and jsonb_array_length(sources) > 0)
);

alter table reported.official_indicator_values enable row level security;

revoke all privileges
on reported.official_indicator_values
from public, anon, authenticated, service_role;

revoke all privileges
on sequence reported.official_indicator_values_official_indicator_value_id_seq
from public, anon, authenticated, service_role;

revoke all privileges
on function reported.reject_official_indicator_mutation()
from public, anon, authenticated, service_role;

grant select, insert
on reported.official_indicator_values
to service_role;

grant usage
on sequence reported.official_indicator_values_official_indicator_value_id_seq
to service_role;

alter table public.official_indicators_v1 enable row level security;

create policy official_indicators_v1_public_read
on public.official_indicators_v1
for select
to anon, authenticated
using (true);

revoke all privileges
on public.official_indicators_v1
from public, anon, authenticated, service_role;

grant select
on public.official_indicators_v1
to anon, authenticated;

-- No update: a changed row is replaced, so published_at always dates its content.
grant select, insert, delete
on public.official_indicators_v1
to service_role;

comment on table reported.official_indicator_values is
    'Append-only official indicator values with every load revision. Private to the service role.';
comment on table public.official_indicators_v1 is
    'Latest published official indicator values. Read-only for anonymous clients.';

commit;
