# CLAUDE.md — `supabase/` (schema authority)

PostgreSQL/Supabase. `migrations/` in Git is the schema authority; the remote DB is shared and may
already contain applied migrations/data.

## Rules

- Forward-only. NEVER edit a merged or applied migration. New file:
  `YYYYMMDDHHMMSS_snake_name.sql` with a timestamp later than every existing one.
- One schema PR in flight: merge → deploy → verify before the next.
- Legacy `core`, `ops`, `analytics`, `public.bank_metrics`: frozen, never reinterpret in place.
- v1 schemas (responsibility-based): `evidence`, `registry`, `reported`, `semantic`, `metrics`,
  `audit`, `serving`. Public contracts are versioned (`*_v1`); `public.regulatory_bank_metrics_v1` is absent.
- Money/ratios: `numeric`, never float.
- Security defaults: RLS enabled, runtime `service_role` gets the narrowest privileges
  (SELECT-only or column-level INSERT); `anon`/`authenticated`/`PUBLIC` get nothing; avoid
  SECURITY DEFINER; views are `security_invoker`. Tables are append-only where the design says so.
- No seed data unless the roadmap item says so; no secrets in SQL.
- Do not run `supabase db push`, repair, reset, or any remote mutation. Production deploy is a
  manual, main-only GitHub workflow with pinned tooling.
- Destructive DDL is blocked by `scripts/validate_production_migrations.py`; unapproved destructive
  migration = stop and report.
- Validate locally via CI-equivalent ephemeral DB (rebuild all migrations + lint +
  `tests/migration_smoke.sql`); `.temp/` is local CLI state — ignore it, never commit secrets from it.

## Where to read

Current migration list and deployment state: `docs/context/current-state.md`.
Semantics: ADR 0003–0009 (read only the relevant one). Ops rules: `docs/operations/operational-contract.md`.
