-- A business that can remove its last owner has locked itself out
-- with nobody left to put it back.
--
-- The application already refuses to let somebody change their own
-- membership, which stops the obvious mis-click. It does not stop
-- the shape that actually happens: two owners, each demotes or
-- suspends the other, and now there are none. Neither of them did
-- anything the rule forbade.
--
-- Recovering from that means a support request and somebody with
-- the service key editing a row by hand. It is not a rare shape --
-- it is a disagreement between two people who both have the
-- button -- and it belongs in the schema rather than in whichever
-- endpoint happens to be the one being used, because there are two
-- routes to it and only one of them was ever guarded.

create or replace function app.keep_one_owner()
returns trigger
language plpgsql
-- security definer so the count sees every membership in the
-- organisation. Read through the caller's own policies it would
-- see only what they may see, and a manager who cannot see the
-- owners would conclude there are none.
security definer
set search_path = public, pg_catalog
as $$
declare
  owners int;
  others int;
begin
  -- Only a change that could remove an owner is worth counting for.
  if not (
    (tg_op = 'UPDATE'
     and old.role = 'owner'
     and old.status = 'active'
     and (new.role <> 'owner' or new.status <> 'active'))
    or (tg_op = 'DELETE'
        and old.role = 'owner'
        and old.status = 'active'
        -- Unless the organisation itself is going, in which case the
        -- cascade is removing every membership and counting what is
        -- left is both pointless and wrong.
        and exists (select 1 from public.organisations
                     where id = old.org_id))
  ) then
    return coalesce(new, old);
  end if;

  select count(*) filter (where role = 'owner'),
         count(*)
    into owners, others
    from public.memberships
   where org_id = old.org_id
     and status = 'active'
     and user_id <> old.user_id;

  -- Somebody left behind with no owner is the lock-out: they can
  -- open the product, they cannot give anybody access, and there is
  -- nobody who can.
  --
  -- Nobody left behind is not. A sole owner of a business they have
  -- wound down, or an account being abandoned, leaves an
  -- organisation with no members at all -- dormant rather than
  -- locked out, and refusing that stranded a person on an old
  -- employer's account they had already left.
  if owners = 0 and others > 0 then
    raise exception
      'This is the last owner of the business, and % other person(s) '
      'still have access. Make somebody else an owner first -- '
      'otherwise they can open it and nobody can administer it.',
      others
      using errcode = 'check_violation';
  end if;

  return coalesce(new, old);
end;
$$;

drop trigger if exists keep_one_owner on public.memberships;
create trigger keep_one_owner
  before update or delete on public.memberships
  for each row execute function app.keep_one_owner();

comment on function app.keep_one_owner() is
  'Refuses the change that leaves an organisation with no active '
  'owner. In the schema rather than in an endpoint because there '
  'are two routes to it -- change the role, or change the status -- '
  'and guarding one of them is guarding neither.';

-- And a business that wants to leave has to be able to.
--
-- The ledger refuses DELETE, which is right: a stock movement is
-- something that happened and the fix for a wrong one is a reversal
-- that stays visible. But deleting an organisation cascades into
-- every table below it, the ledger included, and the trigger refused
-- that too -- so once a business had recorded a single movement, its
-- organisation could not be removed at all.
--
-- Nothing in the product offers to delete one today, which is why
-- this had never been hit. It matters anyway: a customer asking for
-- their data to be removed is a request somebody has to be able to
-- carry out, and "the schema will not let us" is not an answer. Both
-- 0026 and the owner guard above are written assuming an
-- organisation can go, so the assumption may as well be true.
--
-- The exemption is narrow on purpose. A row may be deleted only
-- while its own organisation is already gone, which is true during
-- the cascade and at no other moment -- a DELETE aimed at one
-- movement, or at a day of them, still fails exactly as before.
create or replace function app.ledger_is_append_only()
returns trigger
language plpgsql
-- security definer so the existence check sees the organisations
-- table regardless of the caller's policies. Read through them, a
-- cascade running as a tenant whose organisation row has already
-- gone would look the same as one that never existed.
security definer
set search_path = public, pg_catalog
as $$
begin
  if tg_op = 'DELETE'
     and not exists (select 1 from public.organisations
                      where id = old.org_id)
  then
    -- The organisation is being removed and this is the cascade.
    return old;
  end if;

  raise exception
    'stock_movement is append-only: % is not allowed. Post a reversal '
    '(reason = ''reversal'', source_type = ''movement'', source_id = the '
    'movement being undone) instead of changing history.', tg_op;
end;
$$;
