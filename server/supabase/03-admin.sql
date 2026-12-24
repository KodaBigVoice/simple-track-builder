-- FastTrack update 3: your admin page (…/simple-track-builder/admin/).
-- Before running: put the email you sign in to FastTrack with into the last lines, where it says YOUR EMAIL.
-- Supabase (fasttrack project) → SQL Editor → New query → paste all → Run. Safe to run again.

create table if not exists public.admins (user_id uuid primary key references auth.users (id) on delete cascade);
alter table public.admins enable row level security;

create or replace function public.is_admin() returns boolean
language sql stable security definer set search_path = public as $$
  select exists (select 1 from admins where user_id = auth.uid())
$$;

create or replace function public.admin_overview() returns json
language plpgsql stable security definer set search_path = public as $$
begin
  if not is_admin() then raise exception 'admins only'; end if;
  return json_build_object(
    'accounts', (select count(*) from auth.users),
    'accounts_7d', (select count(*) from auth.users where created_at > now() - interval '7 days'),
    'unlocked', (select count(*) from track_unlocks),
    'exports_7d', (select count(*) from exports where created_at > now() - interval '7 days'),
    'exports_30d', (select count(*) from exports where created_at > now() - interval '30 days'),
    'exports_all', (select count(*) from exports),
    'open_requests', (select count(*) from challenges where status = 'open'),
    'paid_tracks', (select coalesce(sum(credits), 0) from payments),
    'settings', (select row_to_json(s) from app_settings s where id = 1));
end $$;

create or replace function public.admin_requests(p_all boolean default false) returns json
language plpgsql stable security definer set search_path = public as $$
begin
  if not is_admin() then raise exception 'admins only'; end if;
  return coalesce((select json_agg(x order by x.created_at desc) from (
    select c.id, u.email, c.track_key, c.name, c.score, c.message, c.status, c.created_at, c.decided_at,
           c.new_line, t.ref_line
    from challenges c join auth.users u on u.id = c.user_id
    left join track_unlocks t on t.user_id = c.user_id and t.track_key = c.track_key
    where c.status = 'open' or (p_all and c.status in ('approved', 'declined'))
    order by c.created_at desc limit 100) x), '[]'::json);
end $$;

create or replace function public.admin_decide(p_id bigint, p_approve boolean) returns text
language plpgsql security definer set search_path = public as $$
declare c challenges;
begin
  if not is_admin() then raise exception 'admins only'; end if;
  select * into c from challenges where id = p_id and status = 'open';
  if not found then return 'That request has already been dealt with.'; end if;
  if p_approve then
    update track_unlocks set ref_line = c.new_line where user_id = c.user_id and track_key = c.track_key;
    update challenges set status = 'approved', decided_at = now() where id = p_id;
    return 'Approved.';
  end if;
  update challenges set status = 'declined', decided_at = now() where id = p_id;
  return 'Declined.';
end $$;

create or replace function public.admin_users(p_search text default '') returns json
language plpgsql stable security definer set search_path = public as $$
begin
  if not is_admin() then raise exception 'admins only'; end if;
  return coalesce((select json_agg(x order by x.created_at desc) from (
    select u.id, u.email, u.created_at, u.last_sign_in_at,
           coalesce(p.free_used, 0) as free_used, coalesce(p.credits, 0) as credits,
           (select count(*) from track_unlocks t where t.user_id = u.id) as unlocked,
           (select count(*) from exports e where e.user_id = u.id) as exports,
           (select max(created_at) from exports e where e.user_id = u.id) as last_export,
           exists (select 1 from admins a where a.user_id = u.id) as is_admin
    from auth.users u left join profiles p on p.user_id = u.id
    where p_search = '' or u.email ilike '%' || p_search || '%'
    order by u.created_at desc limit 200) x), '[]'::json);
end $$;

create or replace function public.admin_user_tracks(p_user uuid) returns json
language plpgsql stable security definer set search_path = public as $$
begin
  if not is_admin() then raise exception 'admins only'; end if;
  return coalesce((select json_agg(x order by x.created_at desc) from (
    select t.track_key, t.name, t.via, t.created_at,
           (select count(*) from exports e where e.user_id = t.user_id and e.track_key = t.track_key) as downloads
    from track_unlocks t where t.user_id = p_user) x), '[]'::json);
end $$;

create or replace function public.admin_add_credits(p_user uuid, p_credits int) returns int
language plpgsql security definer set search_path = public as $$
declare n int;
begin
  if not is_admin() then raise exception 'admins only'; end if;
  insert into profiles (user_id) values (p_user) on conflict do nothing;
  update profiles set credits = greatest(0, credits + p_credits) where user_id = p_user returning credits into n;
  return n;
end $$;

create or replace function public.admin_exports(p_limit int default 100) returns json
language plpgsql stable security definer set search_path = public as $$
begin
  if not is_admin() then raise exception 'admins only'; end if;
  return coalesce((select json_agg(x order by x.created_at desc) from (
    select e.created_at, u.email, e.name, e.track_key, t.via
    from exports e join auth.users u on u.id = e.user_id
    left join track_unlocks t on t.user_id = e.user_id and t.track_key = e.track_key
    order by e.created_at desc limit least(p_limit, 500)) x), '[]'::json);
end $$;

create or replace function public.admin_settings(p_free_tracks int, p_payments boolean) returns json
language plpgsql security definer set search_path = public as $$
begin
  if not is_admin() then raise exception 'admins only'; end if;
  update app_settings set free_tracks = greatest(0, least(p_free_tracks, 100)), payments_enabled = p_payments where id = 1;
  return (select row_to_json(s) from app_settings s where id = 1);
end $$;

do $$ declare f text; begin
  foreach f in array array['is_admin()','admin_overview()','admin_requests(boolean)','admin_decide(bigint, boolean)',
    'admin_users(text)','admin_user_tracks(uuid)','admin_add_credits(uuid, int)','admin_exports(int)','admin_settings(int, boolean)'] loop
    execute 'revoke all on function public.' || f || ' from public, anon';
    execute 'grant execute on function public.' || f || ' to authenticated';
  end loop;
end $$;

-- make yourself an admin (sign in to FastTrack at least once first, so your account exists)
insert into public.admins (user_id)
  select id from auth.users where lower(email) = lower('YOUR EMAIL')
  on conflict do nothing;
select case when exists (select 1 from public.admins) then 'Admin set up.' else 'No admin yet: check the email at the bottom of this script and run it again.' end as result;
