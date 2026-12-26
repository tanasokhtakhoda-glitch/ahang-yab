-- Ahang-yab durable Telegram webhook queue
-- Run once in Supabase SQL Editor before deploying the application branch.

create table if not exists public.telegram_update_queue (
    id bigint generated always as identity primary key,
    update_id bigint not null unique,
    payload jsonb not null,
    status text not null default 'pending'
        check (status in ('pending', 'processing', 'retry', 'done', 'dead')),
    attempts integer not null default 0,
    available_at timestamptz not null default now(),
    locked_at timestamptz,
    last_error text,
    created_at timestamptz not null default now(),
    processed_at timestamptz
);

create index if not exists telegram_update_queue_ready_idx
    on public.telegram_update_queue (status, available_at, created_at);
create index if not exists telegram_update_queue_stale_idx
    on public.telegram_update_queue (status, locked_at);

alter table public.telegram_update_queue enable row level security;
grant all on public.telegram_update_queue to service_role;
grant usage, select on sequence public.telegram_update_queue_id_seq to service_role;

create or replace function public.claim_telegram_updates(p_limit integer default 1)
returns setof public.telegram_update_queue
language sql
security definer
set search_path = public
as $$
    with candidates as (
        select id
        from public.telegram_update_queue
        where
            (status in ('pending', 'retry') and available_at <= now())
            or (status = 'processing' and locked_at < now() - interval '5 minutes')
        order by created_at
        for update skip locked
        limit greatest(1, least(coalesce(p_limit, 1), 5))
    )
    update public.telegram_update_queue q
    set status = 'processing', attempts = q.attempts + 1, locked_at = now()
    from candidates c
    where q.id = c.id
    returning q.*;
$$;

revoke all on function public.claim_telegram_updates(integer) from public, anon, authenticated;
grant execute on function public.claim_telegram_updates(integer) to service_role;
