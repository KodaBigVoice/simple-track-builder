-- FastTrack update 2: re-download protection and "it's the same track" requests.
-- Supabase (fasttrack project) → SQL Editor → New query → paste all → Run. Safe to run again.

alter table public.track_unlocks add column if not exists ref_line jsonb;   -- the track's shape when it was unlocked

-- "It's still the same track" requests, for you to approve
create table if not exists public.challenges (
  id bigint generated always as identity primary key,
  user_id uuid not null references auth.users (id) on delete cascade,
  track_key text not null,
  name text,
  score real,                      -- how much of the lap still matched (0 to 1)
  new_line jsonb,                  -- the shape they tried to download
  message text,
  status text not null default 'draft' check (status in ('draft', 'open', 'approved', 'declined')),
  created_at timestamptz not null default now(),
  decided_at timestamptz
);
create unique index if not exists challenges_one_live on public.challenges (user_id, track_key) where status in ('draft', 'open');
alter table public.challenges enable row level security;
drop policy if exists "own challenges" on public.challenges;
create policy "own challenges" on public.challenges for select to authenticated using (user_id = auth.uid());

-- export_check now also stores the shape on first unlock (p_line)
drop function if exists public.export_check(text, text, boolean);
create or replace function public.export_check(p_key text, p_name text, p_commit boolean, p_line jsonb default null)
returns json language plpgsql security definer set search_path = public as $$
declare u uuid := auth.uid(); s app_settings; p profiles; via text;
begin
  if u is null then raise exception 'not signed in'; end if;
  if p_key is null or p_key !~ '^[A-Za-z0-9_-]{6,40}$' then raise exception 'bad track key'; end if;
  insert into profiles (user_id) values (u) on conflict do nothing;
  select * into s from app_settings where id = 1;
  select * into p from profiles where user_id = u for update;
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
      insert into track_unlocks (user_id, track_key, name, via, ref_line) values (u, p_key, left(p_name, 120), 'free', p_line);
    elsif via = 'credit' then
      update profiles set credits = credits - 1 where user_id = u;
      insert into track_unlocks (user_id, track_key, name, via, ref_line) values (u, p_key, left(p_name, 120), 'credit', p_line);
    else  -- unlocked before shapes were kept: this download becomes the reference
      update track_unlocks set ref_line = p_line where user_id = u and track_key = p_key and ref_line is null and p_line is not null;
    end if;
    insert into exports (user_id, track_key, name) values (u, p_key, left(p_name, 120));
    select * into p from profiles where user_id = u;
  end if;
  return json_build_object('allowed', true, 'via', via,
    'free_left', greatest(s.free_tracks - p.free_used, 0), 'credits', p.credits,
    'payments_enabled', s.payments_enabled);
end $$;

-- the shape an unlocked track is compared against
create or replace function public.track_ref(p_key text) returns jsonb
language sql stable security definer set search_path = public as $$
  select ref_line from track_unlocks where user_id = auth.uid() and track_key = p_key
$$;

-- the export server records a failed match, so a request can follow
create or replace function public.note_mismatch(p_key text, p_name text, p_score real, p_line jsonb) returns void
language plpgsql security definer set search_path = public as $$
begin
  if auth.uid() is null then raise exception 'not signed in'; end if;
  delete from challenges where user_id = auth.uid() and track_key = p_key and status = 'draft';
  if exists (select 1 from challenges where user_id = auth.uid() and track_key = p_key and status = 'open') then
    update challenges set score = p_score, new_line = p_line, name = left(p_name, 120)
      where user_id = auth.uid() and track_key = p_key and status = 'open';
  else
    insert into challenges (user_id, track_key, name, score, new_line) values (auth.uid(), p_key, left(p_name, 120), p_score, p_line);
  end if;
end $$;

-- the person says why it's the same track
create or replace function public.submit_challenge(p_key text, p_message text) returns boolean
language plpgsql security definer set search_path = public as $$
begin
  update challenges set message = left(trim(p_message), 1000), status = 'open', created_at = now()
    where user_id = auth.uid() and track_key = p_key and status in ('draft', 'open');
  return found;
end $$;

-- YOU run these in the SQL Editor:  select * from open_challenges;   then   select approve_challenge(<id>);  or  select decline_challenge(<id>);
create or replace view public.open_challenges with (security_invoker = true) as
  select c.id, u.email, c.name, round((c.score * 100)::numeric) as percent_matching, c.message, c.created_at
  from public.challenges c join auth.users u on u.id = c.user_id where c.status = 'open' order by c.created_at;
revoke all on public.open_challenges from anon, authenticated;

create or replace function public.approve_challenge(p_id bigint) returns text
language plpgsql security definer set search_path = public as $$
declare c challenges;
begin
  select * into c from challenges where id = p_id and status = 'open';
  if not found then return 'No open request with that id.'; end if;
  update track_unlocks set ref_line = c.new_line where user_id = c.user_id and track_key = c.track_key;
  update challenges set status = 'approved', decided_at = now() where id = p_id;
  return 'Approved: their new shape is now the reference, so they can download it again.';
end $$;

create or replace function public.decline_challenge(p_id bigint) returns text
language plpgsql security definer set search_path = public as $$
begin
  update challenges set status = 'declined', decided_at = now() where id = p_id and status = 'open';
  return case when found then 'Declined.' else 'No open request with that id.' end;
end $$;

revoke all on function public.export_check(text, text, boolean, jsonb) from public, anon;
revoke all on function public.track_ref(text) from public, anon;
revoke all on function public.note_mismatch(text, text, real, jsonb) from public, anon;
revoke all on function public.submit_challenge(text, text) from public, anon;
revoke all on function public.approve_challenge(bigint) from public, anon, authenticated;
revoke all on function public.decline_challenge(bigint) from public, anon, authenticated;
grant execute on function public.export_check(text, text, boolean, jsonb) to authenticated;
grant execute on function public.track_ref(text) to authenticated;
grant execute on function public.note_mismatch(text, text, real, jsonb) to authenticated;
grant execute on function public.submit_challenge(text, text) to authenticated;
