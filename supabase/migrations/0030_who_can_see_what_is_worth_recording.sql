-- Access changes belong in the history too.
--
-- 0026 watched ten tables carrying figures that reach a decision.
-- It did not watch public.memberships, because at the time nothing
-- could change one: the People screen showed a member's role and
-- their branches and offered no way to alter either.
--
-- Now it does, and "who could see the Lahore numbers in March" is
-- exactly the question somebody asks six months later, usually
-- with a reason. An access change that leaves no trace is the one
-- gap in an audit that makes the rest of it worth less.
--
-- memberships has no `id` column -- it is keyed on (org_id,
-- user_id) -- so the generic trigger, which reads `id` out of the
-- row, cannot be pointed at it as it stands. The user_id is the
-- record's identity here and is what the history should name.

create or replace function app.note_membership_change()
returns trigger
language plpgsql
security definer
set search_path = public, pg_catalog
as $$
declare
  before jsonb;
  after  jsonb;
  f      text;
  old_v  text;
  new_v  text;
begin
  if tg_op = 'DELETE' then
    before := to_jsonb(old);
    insert into public.record_changes
      (org_id, table_name, record_id, record_label, field, was, became)
    select (before ->> 'org_id')::uuid, 'memberships',
           (before ->> 'user_id')::uuid,
           coalesce(before ->> 'email', before ->> 'user_id'),
           '(removed)', before::text, null
     where exists (select 1 from public.organisations
                    where id = (before ->> 'org_id')::uuid);
    return old;
  end if;

  before := to_jsonb(old);
  after  := to_jsonb(new);
  -- Role, branches and status. Not the email, which Supabase owns
  -- and which changing is not an access decision.
  foreach f in array array['role', 'location_ids', 'status'] loop
    old_v := before ->> f;
    new_v := after  ->> f;
    if old_v is distinct from new_v then
      insert into public.record_changes
        (org_id, table_name, record_id, record_label, field, was, became)
      values ((after ->> 'org_id')::uuid, 'memberships',
              (after ->> 'user_id')::uuid,
              coalesce(after ->> 'email', after ->> 'user_id'),
              f, old_v, new_v);
    end if;
  end loop;
  return new;
end;
$$;

comment on function app.note_membership_change() is
  'The membership version of app.note_record_change. Separate '
  'because memberships is keyed on (org_id, user_id) and has no id '
  'column for the generic trigger to read.';

drop trigger if exists record_change_memberships on public.memberships;
create trigger record_change_memberships
  after update or delete on public.memberships
  for each row execute function app.note_membership_change();
