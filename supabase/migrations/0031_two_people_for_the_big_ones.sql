-- Some things should take two people.
--
-- Everything in this product has been one person pressing a button,
-- which is right for almost all of it: a storekeeper recording a
-- receipt does not need a committee. But a few actions are where a
-- business loses money quietly, and they share a shape -- one
-- person can do them alone, they are plausible on their own, and
-- the loss only shows up in aggregate months later.
--
--   writing stock off          the classic shrinkage route
--   raising a credit limit     the order that was never going to be paid
--   recording money received   a receivable cleared that nobody paid
--   correcting a receipt       moves landed cost between items
--
-- Maker-checker, properly: the action does not happen and then get
-- reviewed. It is held, and a second person releases it. Review
-- after the fact is a different and much weaker thing, because the
-- money has already gone.
--
-- The rule that makes it worth anything is that the checker is not
-- the maker. Enforced here, in a check constraint and a policy, and
-- not only in the application -- the whole point of a control is
-- that it holds when the code above it is wrong.

create table public.approval_rules (
  id          uuid primary key default gen_random_uuid(),
  org_id      uuid not null references public.organisations (id)
                   on delete cascade,
  -- What kind of action. Matched against the kinds the application
  -- knows how to replay; a rule naming anything else would hold
  -- actions that can never be released.
  kind        text not null,
  -- Held only above this. Zero means always, which is what an
  -- importer who wants every write-off seen will set. Null means
  -- the rule is off without being deleted, so turning it back on
  -- does not lose the threshold somebody agreed.
  over_amount numeric(18,2),
  created_at  timestamptz not null default now(),
  created_by  uuid references auth.users (id) default auth.uid()
);

create unique index approval_rules_kind_idx
  on public.approval_rules (org_id, kind);

comment on table public.approval_rules is
  'Which kinds of action wait for a second person, and above what '
  'amount. over_amount null switches a rule off without losing the '
  'threshold somebody agreed.';

create table public.approvals (
  id            uuid primary key default gen_random_uuid(),
  org_id        uuid not null references public.organisations (id)
                     on delete cascade,
  kind          text not null,
  -- The action, exactly as it would have been performed. Replayed
  -- on approval rather than re-entered, so what is released is what
  -- was asked for and not somebody's reading of a summary.
  payload       jsonb not null,
  -- And the same thing in a sentence, because a checker should not
  -- have to read json to know what they are releasing.
  summary       text not null,
  amount        numeric(18,2),
  state         text not null default 'waiting'
                     check (state in ('waiting', 'approved', 'declined',
                                      'withdrawn')),
  requested_at  timestamptz not null default now(),
  requested_by  uuid not null references auth.users (id)
                     default auth.uid(),
  decided_at    timestamptz,
  decided_by    uuid references auth.users (id),
  why           text,
  -- What happened when it was replayed. A release that failed is
  -- not an approval that failed, and the two must not look alike
  -- on the screen.
  outcome       text,

  -- The rule, in the schema. An application that forgets to check
  -- cannot write a row where they are the same person.
  constraint approvals_two_people
    check (decided_by is null or decided_by <> requested_by)
);

create index approvals_waiting_idx
  on public.approvals (org_id, state, requested_at desc);

comment on table public.approvals is
  'Actions held for a second person. The payload is replayed on '
  'approval rather than re-entered, so what is released is what was '
  'asked for. A checker cannot be the maker: that is a check '
  'constraint, not a convention.';

alter table public.approval_rules enable row level security;
alter table public.approvals      enable row level security;

create policy ar_read on public.approval_rules for select
  using (org_id in (select app.org_ids()));
create policy ar_write on public.approval_rules for insert
  with check (org_id in (select app.org_ids())
              and (select app.has_role(org_id, array['owner'])));
create policy ar_update on public.approval_rules for update
  using (org_id in (select app.org_ids())
         and (select app.has_role(org_id, array['owner'])));
create policy ar_delete on public.approval_rules for delete
  using (org_id in (select app.org_ids())
         and (select app.has_role(org_id, array['owner'])));

-- Everybody in the business can see what is waiting. A queue only
-- its approvers can read is a queue where the person who raised the
-- request cannot tell whether it is still waiting, so they raise it
-- again.
create policy ap_read on public.approvals for select
  using (org_id in (select app.org_ids()));

-- Anybody who could have done the action can ask for it.
create policy ap_insert on public.approvals for insert
  with check (org_id in (select app.org_ids())
              and requested_by = (select auth.uid()));

-- Deciding is for an owner, a manager or an accountant, and never
-- for the person who asked. The USING clause is the gate on which
-- rows may be touched at all; the WITH CHECK is the gate on what
-- they may become. Both are needed: without the first, anybody
-- could reach the row; without the second, an approver could
-- rewrite somebody else's decision.
create policy ap_decide on public.approvals for update
  using (org_id in (select app.org_ids())
         and state = 'waiting'
         and requested_by <> (select auth.uid())
         and (select app.has_role(org_id,
                array['owner', 'manager', 'accountant'])))
  with check (org_id in (select app.org_ids())
              and decided_by = (select auth.uid()));

-- Withdrawing your own request is not deciding it, and is allowed.
-- A separate policy because the two differ in exactly the way that
-- matters: this one requires that it *is* you.
create policy ap_withdraw on public.approvals for update
  using (org_id in (select app.org_ids())
         and state = 'waiting'
         and requested_by = (select auth.uid()))
  with check (org_id in (select app.org_ids())
              and state in ('waiting', 'withdrawn'));

-- No delete policy. A request that was declined is the most useful
-- row in the table six months later.

-- What is waiting, with the people named.
create view public.approval_queue
with (security_invoker = true) as
  select a.org_id,
         a.id,
         a.kind,
         a.summary,
         a.amount,
         a.state,
         a.requested_at,
         a.requested_by,
         coalesce(mr.email, '(unknown)') as requested_by_email,
         a.decided_at,
         coalesce(md.email, '')          as decided_by_email,
         a.why,
         a.outcome,
         -- Whether the person reading this may decide it. The
         -- screen needs it to show a button that will work, rather
         -- than one that fails on a policy.
         (a.state = 'waiting'
          and a.requested_by <> (select auth.uid())
          and (select app.has_role(a.org_id,
                 array['owner', 'manager', 'accountant'])))
                                         as yours_to_decide
    from public.approvals a
    left join public.memberships mr
      on mr.user_id = a.requested_by and mr.org_id = a.org_id
    left join public.memberships md
      on md.user_id = a.decided_by and md.org_id = a.org_id;

comment on view public.approval_queue is
  'public.approvals with the people named and whether the reader '
  'may decide each one -- so a screen can offer a button that works '
  'rather than one that fails on a policy.';
