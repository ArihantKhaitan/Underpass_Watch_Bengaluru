-- Citizen reports for Underpass Watch.
-- The table is closed to the API (RLS on, no policies). The app talks to it only
-- through the four functions below, so the publishable key can't read or edit rows
-- directly. Client addresses never reach the database: the app sends a salted hash.

create table if not exists public.uw_reports (
  id           bigint generated always as identity primary key,
  underpass_id text        not null check (length(underpass_id) between 1 and 64),
  status       text        not null check (status in ('flooded', 'clear')),
  client_hash  text        not null check (length(client_hash) between 8 and 64),
  created_at   timestamptz not null default now()
);
create index if not exists uw_reports_up_time on public.uw_reports (underpass_id, created_at);
create index if not exists uw_reports_time on public.uw_reports (created_at);
alter table public.uw_reports enable row level security;

-- sha256 of the admin token (the token itself is never stored)
create table if not exists public.uw_admin (
  id         int primary key default 1 check (id = 1),
  token_sha256 text not null
);
alter table public.uw_admin enable row level security;

-- Add a report unless the same client reported this underpass in the last 10 minutes.
create or replace function public.uw_add_report(p_underpass_id text, p_status text, p_client_hash text)
returns boolean
language plpgsql security definer set search_path = ''
as $$
begin
  if exists (select 1 from public.uw_reports
             where underpass_id = p_underpass_id and client_hash = p_client_hash
               and created_at >= now() - interval '10 minutes') then
    return false;
  end if;
  insert into public.uw_reports (underpass_id, status, client_hash)
  values (p_underpass_id, p_status, p_client_hash);
  return true;
end $$;

-- Recent reports, without client hashes. Window capped at 30 days.
create or replace function public.uw_recent_reports(p_window_min int)
returns table (underpass_id text, status text, created_at timestamptz)
language sql stable security definer set search_path = ''
as $$
  select r.underpass_id, r.status, r.created_at from public.uw_reports r
  where r.created_at >= now() - make_interval(mins => least(greatest(p_window_min, 1), 43200))
$$;

create or replace function public.uw_report_counts(p_underpass_id text, p_window_min int)
returns table (status text, n bigint)
language sql stable security definer set search_path = ''
as $$
  select r.status, count(*) from public.uw_reports r
  where r.underpass_id = p_underpass_id
    and r.created_at >= now() - make_interval(mins => least(greatest(p_window_min, 1), 43200))
  group by r.status
$$;

-- Full export, only with the admin token.
create or replace function public.uw_export_reports(p_token text)
returns table (underpass_id text, status text, client_hash text, created_at timestamptz)
language plpgsql stable security definer set search_path = ''
as $$
begin
  if p_token is null or not exists (
      select 1 from public.uw_admin a
      where a.token_sha256 = encode(extensions.digest(p_token, 'sha256'), 'hex')) then
    raise exception 'forbidden' using errcode = '42501';
  end if;
  return query select r.underpass_id, r.status, r.client_hash, r.created_at
               from public.uw_reports r order by r.created_at;
end $$;

revoke all on function public.uw_add_report(text, text, text) from public;
revoke all on function public.uw_recent_reports(int) from public;
revoke all on function public.uw_report_counts(text, int) from public;
revoke all on function public.uw_export_reports(text) from public;
grant execute on function public.uw_add_report(text, text, text) to anon, authenticated;
grant execute on function public.uw_recent_reports(int) to anon, authenticated;
grant execute on function public.uw_report_counts(text, int) to anon, authenticated;
grant execute on function public.uw_export_reports(text) to anon, authenticated;
