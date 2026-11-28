-- Who signed in, when, and from roughly where.
--
-- An access review asks three questions. Who can get in -- which
-- memberships answers. Who changed what -- which record_changes
-- answers. And who has actually been getting in, which nothing
-- answered at all.
--
-- The third is the one that finds a leaver whose account was never
-- withdrawn, or a shared login with sessions from two cities in the
-- same hour. Supabase keeps its own auth log, and it is not
-- readable from here: it lives outside the schema, behind the
-- service key, and is not scoped to an organisation. So this is our
-- own record, written by the sign-in endpoint, of the thing this
-- product can actually see.
--
-- Deliberately thin. No user agent, no fingerprint, no precise
-- location -- a sign-in log is itself worth very little to an
-- attacker and a detailed one is worth rather more, and none of
-- that detail answers the question the review is asking.

create table public.sign_ins (
  id          uuid primary key default gen_random_uuid(),
  org_id      uuid references public.organisations (id)
                   on delete cascade,
  user_id     uuid not null references auth.users (id)
                   on delete cascade,
  email       text not null,
  at          timestamptz not null default now(),
  -- Truncated on the way in: the last octet of an IPv4 address and
  -- everything past the network part of an IPv6 one are dropped.
  -- Enough to notice two cities in an hour, not enough to be a
  -- location history of somebody's week.
  from_rough  text,
  ok          boolean not null default true
);

create index sign_ins_recent_idx on public.sign_ins (org_id, at desc);
create index sign_ins_who_idx    on public.sign_ins (user_id, at desc);

comment on table public.sign_ins is
  'Who signed in and when. The question an access review asks that '
  'memberships and record_changes cannot answer: not who may get '
  'in, but who has been. Addresses are truncated on the way in -- '
  'enough to notice two cities in an hour, not enough to be a '
  'location history.';

alter table public.sign_ins enable row level security;

-- An owner or a manager sees the business's sign-ins, because that
-- is who does an access review. Everybody sees their own, because a
-- person should be able to check whether somebody else has been
-- using their account, and a log they cannot read is no use to them
-- at all.
create policy si_read on public.sign_ins for select
  using (user_id = (select auth.uid())
         or (org_id in (select app.org_ids())
             and (select app.has_role(org_id,
                    array['owner', 'manager']))));

-- Written by the server as the signing-in user. No update and no
-- delete policy at all: a sign-in log somebody can edit is not a
-- sign-in log.
create policy si_write on public.sign_ins for insert
  with check (user_id = (select auth.uid()));

-- Everything that changed, in one place, with the people named.
--
-- record_changes has who, and sign_ins has who was here. Reading
-- them separately means holding two orderings in your head to
-- answer "what happened on Tuesday", which is the question.
create view public.what_happened
with (security_invoker = true) as
  select c.org_id,
         c.changed_at                  as at,
         'change'                      as sort,
         c.table_name                  as subject,
         c.record_label                as record,
         c.field,
         c.was,
         c.became,
         coalesce(m.email, '(unknown)') as who
    from public.record_changes c
    left join public.memberships m
      on m.user_id = c.changed_by and m.org_id = c.org_id
  union all
  select s.org_id,
         s.at,
         'sign-in',
         'access',
         s.email,
         case when s.ok then 'signed in' else 'refused' end,
         null,
         s.from_rough,
         s.email
    from public.sign_ins s;

comment on view public.what_happened is
  'Changes and sign-ins on one timeline. Two logs read separately '
  'mean holding two orderings in your head to answer "what '
  'happened on Tuesday", which is the question an access review '
  'actually asks.';
