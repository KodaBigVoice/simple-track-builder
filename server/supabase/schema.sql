-- FastTrack accounts: free-track allowance, credits, unlocked tracks.
-- Paste the whole file into Supabase: SQL Editor -> New query -> Run.
-- Safe to run again: everything is "if not exists" / "or replace".

-- one row of settings you can change from the Table Editor
create table if not exists public.app_settings (
  id int primary key default 1 check (id = 1),
  free_tracks int not null default 1,          -- free tracks per account
  payments_enabled boolean not null default false
);
insert into public.app_settings (id) values (1) on conflict (id) do nothing;

create table if not exists public.profiles (
  user_id uuid primary key references auth.users (id) on delete cascade,
  credits int not null default 0 check (credits >= 0),   -- paid tracks not yet used
  free_used int not null default 0,
  created_at timestamptz not null default now()
);

-- a track, once unlocked, can be re-exported free forever
create table if not exists public.track_unlocks (
  user_id uuid not null references auth.users (id) on delete cascade,
  track_key text not null check (track_key ~ '^[A-Za-z0-9_-]{6,40}$'),
  name text,
  via text not null check (via in ('free', 'credit', 'admin')),
  created_at timestamptz not null default now(),
  primary key (user_id, track_key)
);

create table if not exists public.exports (
  id bigint generated always as identity primary key,
  user_id uuid not null references auth.users (id) on delete cascade,
  track_key text not null,
  name text,
  created_at timestamptz not null default now()
);

create table if not exists public.payments (
  stripe_session text primary key,              -- stops a webhook being counted twice
  user_id uuid not null references auth.users (id) on delete cascade,
  credits int not null,
  amount_pence int,
  created_at timestamptz not null default now()
);

alter table public.app_settings enable row level security;
alter table public.profiles enable row level security;
alter table public.track_unlocks enable row level security;
alter table public.exports enable row level security;
alter table public.payments enable row level security;

-- people can read their own rows; nobody writes directly (the functions below do that)
drop policy if exists "own profile" on public.profiles;
create policy "own profile" on public.profiles for select to authenticated using (user_id = auth.uid());
drop policy if exists "own unlocks" on public.track_unlocks;
create policy "own unlocks" on public.track_unlocks for select to authenticated using (user_id = auth.uid());
drop policy if exists "own exports" on public.exports;
create policy "own exports" on public.exports for select to authenticated using (user_id = auth.uid());

-- what the builder shows: free tracks left, credits, unlocked tracks
create or replace function public.my_status()
returns json language plpgsql security definer set search_path = public as $$
declare u uuid := auth.uid(); s app_settings; p profiles;
begin
  if u is null then raise exception 'not signed in'; end if;
  insert into profiles (user_id) values (u) on conflict do nothing;
  select * into s from app_settings where id = 1;
  select * into p from profiles where user_id = u;
  return json_build_object(
    'free_left', greatest(s.free_tracks - p.free_used, 0),
    'credits', p.credits,
    'unlocked', (select count(*) from track_unlocks where user_id = u),
    'payments_enabled', s.payments_enabled);
end $$;

-- the export server calls this with the person's own sign-in token.
-- p_commit false: "would this be allowed?"  p_commit true: use up a free track or credit and log it.
create or replace function public.export_check(p_key text, p_name text, p_commit boolean)
returns json language plpgsql security definer set search_path = public as $$
declare u uuid := auth.uid(); s app_settings; p profiles; via text;
begin
  if u is null then raise exception 'not signed in'; end if;
  if p_key is null or p_key !~ '^[A-Za-z0-9_-]{6,40}$' then raise exception 'bad track key'; end if;
  insert into profiles (user_id) values (u) on conflict do nothing;
  select * into s from app_settings where id = 1;
  select * into p from profiles where user_id = u for update;      -- one export at a time per person
  if exists (select 1 from track_unlocks where user_id = u and track_key = p_key) then via := 'unlocked';
  elsif p.free_used < s.free_tracks then via := 'free';
  elsif p.credits > 0 then via := 'credit';
  else
    return json_build_object('allowed', false, 'reason', 'no_tracks_left',
      'free_left', 0, 'credits', 0, 'payments_enabled', s.payments_enabled);
  end if;
  if p_commit then
    if via = 'free' then
      update profiles set free_used = free_used + 1 where user_id = u;
      insert into track_unlocks (user_id, track_key, name, via) values (u, p_key, left(p_name, 120), 'free');
    elsif via = 'credit' then
      update profiles set credits = credits - 1 where user_id = u;
      insert into track_unlocks (user_id, track_key, name, via) values (u, p_key, left(p_name, 120), 'credit');
    end if;
    insert into exports (user_id, track_key, name) values (u, p_key, left(p_name, 120));
    select * into p from profiles where user_id = u;
  end if;
  return json_build_object('allowed', true, 'via', via,
    'free_left', greatest(s.free_tracks - p.free_used, 0), 'credits', p.credits,
    'payments_enabled', s.payments_enabled);
end $$;

-- Stripe webhook only (runs with the service key): add paid credits once per checkout session
create or replace function public.add_credits(p_user uuid, p_credits int, p_session text, p_amount int)
returns boolean language plpgsql security definer set search_path = public as $$
begin
  insert into payments (stripe_session, user_id, credits, amount_pence) values (p_session, p_user, p_credits, p_amount)
    on conflict (stripe_session) do nothing;
  if not found then return false; end if;
  insert into profiles (user_id) values (p_user) on conflict do nothing;
  update profiles set credits = credits + p_credits where user_id = p_user;
  return true;
end $$;

revoke all on function public.my_status() from public, anon;
revoke all on function public.export_check(text, text, boolean) from public, anon;
revoke all on function public.add_credits(uuid, int, text, int) from public, anon, authenticated;
grant execute on function public.my_status() to authenticated;
grant execute on function public.export_check(text, text, boolean) to authenticated;
grant execute on function public.add_credits(uuid, int, text, int) to service_role;
