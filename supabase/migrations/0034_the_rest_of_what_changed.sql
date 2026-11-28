-- 0026 audited ten tables. These are the rest that matter.
--
-- The ten were the ones that existed and reached a decision. Five
-- more tables have been added since and three were skipped, and
-- each of the eight carries a figure somebody could change after
-- the fact to make a number come out differently:
--
--   service_jobs      hours and parts, warranty and repeat flags --
--                     the numbers a service contract is priced from
--   invoices          the amount and the dates it is judged against
--   accounts          the chart the statements are built on
--   commitments       money the business has said it will pay
--   contacts          who to ring, which matters when it is wrong
--   organisations      the name on everything
--   approval_rules    the threshold that decides what waits for a
--                     second person
--   item_machines     which reagents a placement consumes, which is
--                     what its recovery figure is computed from
--
-- approval_rules deserves a line of its own. Somebody lowering the
-- amount above which their own write-offs wait, doing one, and
-- putting it back is the textbook way round a maker-checker
-- control, and until now it left no trace at all. The approval
-- itself was recorded; the rule that decided whether there would be
-- one was not.
--
-- item_machines has no id column -- it is keyed on (org_id,
-- item_id, machine_id) -- so like memberships in 0030 it gets a
-- trigger of its own rather than the generic one.

create or replace function app.watched_fields(t text)
returns text[]
language sql
immutable
as $$
  select case t
    when 'items' then array[
      'sku', 'description', 'category', 'uom', 'lead_time_days',
      'lead_time_days_std', 'is_clinical_critical', 'list_price',
      'is_generic', 'is_active', 'supplier_id']
    when 'suppliers' then array[
      'code', 'name', 'country', 'currency', 'lead_time_days']
    when 'customers' then array[
      'code', 'name', 'payment_terms_days', 'credit_limit',
      'is_public_sector', 'is_intercompany']
    when 'locations' then array['code', 'name', 'is_active',
                                'is_warehouse']
    when 'purchase_orders' then array[
      'po_number', 'supplier_id', 'location_id', 'currency',
      'fx_rate', 'status', 'expected_at']
    when 'po_lines' then array['qty', 'unit_price']
    when 'shipments' then array[
      'reference', 'supplier_id', 'mode', 'status', 'etd', 'eta']
    when 'shipment_costs' then array[
      'kind', 'allocate_by', 'amount', 'currency', 'fx_rate']
    when 'employees' then array[
      'employee_no', 'name', 'department', 'basic_monthly',
      'allowances_monthly', 'medical_monthly', 'employer_pf_rate',
      'employee_pf_rate', 'is_active', 'left_on']
    when 'machines' then array[
      'machine_key', 'customer_id', 'location_id', 'capital_cost',
      'contract_months', 'expected_monthly_tests', 'revenue_per_test',
      'reagent_margin_pct', 'status']

    -- Added here.
    when 'service_jobs' then array[
      'job_no', 'machine_id', 'location_id', 'opened_date',
      'closed_date', 'labour_hours', 'labour_hours_billed',
      'parts_cost', 'parts_charged', 'is_warranty',
      'is_repeat_visit', 'downtime_days']
    -- amount_paid is left out on purpose: it moves every time a
    -- payment is allocated, which is an ordinary event with its own
    -- record in public.payments. Auditing it would bury the changes
    -- that are decisions under a stream of ones that are not.
    when 'invoices' then array[
      'invoice_no', 'customer_id', 'location_id', 'invoice_date',
      'due_date', 'amount', 'currency']
    when 'accounts' then array['code', 'name', 'kind', 'is_active']
    when 'commitments' then array[
      'label', 'kind', 'amount', 'due_date', 'is_committed']
    when 'contacts' then array[
      'name', 'role', 'email', 'phone', 'is_primary']
    when 'organisations' then array['name', 'base_currency']
    when 'approval_rules' then array['kind', 'over_amount']
    else array[]::text[]
  end;
$$;

create or replace function app.record_label(t text, row_json jsonb)
returns text
language sql
immutable
as $$
  select coalesce(
    case t
      when 'items'           then row_json ->> 'sku'
      when 'suppliers'       then row_json ->> 'code'
      when 'customers'       then row_json ->> 'code'
      when 'locations'       then row_json ->> 'code'
      when 'purchase_orders' then row_json ->> 'po_number'
      when 'shipments'       then row_json ->> 'reference'
      when 'employees'       then row_json ->> 'employee_no'
      when 'machines'        then row_json ->> 'machine_key'
      when 'service_jobs'    then row_json ->> 'job_no'
      when 'invoices'        then row_json ->> 'invoice_no'
      when 'accounts'        then row_json ->> 'code'
      when 'commitments'     then row_json ->> 'label'
      when 'contacts'        then row_json ->> 'name'
      when 'organisations'   then row_json ->> 'name'
      -- A rule names the action it holds, which is what somebody
      -- reading the history is looking for: "the threshold on
      -- write-offs", not a uuid.
      when 'approval_rules'  then row_json ->> 'kind'
    end,
    case t
      when 'po_lines'       then 'line on ' || (row_json ->> 'po_id')
      when 'shipment_costs' then 'charge on ' ||
                                 (row_json ->> 'shipment_id')
    end
  );
$$;

-- An organisation has no org_id column: it IS the organisation, so
-- its own id is the one to file under. Without this the trigger
-- wrote a null org_id and the rename failed on a not-null
-- constraint, taking the rename with it.
--
-- Written as a fallback rather than a special case, so the next
-- table shaped like this one works without a second edit here.
create or replace function app.note_record_change()
returns trigger
language plpgsql
security definer
set search_path = public, pg_catalog
as $$
declare
  t      text := tg_table_name;
  before jsonb;
  after  jsonb;
  f      text;
  old_v  text;
  new_v  text;
  owner  uuid;
begin
  if tg_op = 'DELETE' then
    before := to_jsonb(old);
    owner := coalesce((before ->> 'org_id')::uuid,
                      (before ->> 'id')::uuid);
    -- Only while the organisation is still there. See 0026: an
    -- organisation leaving takes its history with it by the same
    -- cascade, so there is nothing to record and nowhere to put it.
    insert into public.record_changes
      (org_id, table_name, record_id, record_label, field, was, became)
    select owner, t, (before ->> 'id')::uuid,
           app.record_label(t, before), '(deleted)',
           before::text, null
     where exists (select 1 from public.organisations
                    where id = owner);
    return old;
  end if;

  before := to_jsonb(old);
  after  := to_jsonb(new);
  owner := coalesce((after ->> 'org_id')::uuid, (after ->> 'id')::uuid);
  foreach f in array app.watched_fields(t) loop
    old_v := before ->> f;
    new_v := after  ->> f;
    -- `is distinct from`, so null to a value and a value to null
    -- both count.
    if old_v is distinct from new_v then
      insert into public.record_changes
        (org_id, table_name, record_id, record_label, field, was, became)
      values (owner, t, (after ->> 'id')::uuid,
              app.record_label(t, after), f, old_v, new_v);
    end if;
  end loop;
  return new;
end;
$$;

-- update or delete, not insert.
--
-- 0026 chose that deliberately and this matches it. An insert
-- trigger writes one row per watched field, so recording a single
-- invoice would put seven rows in the history saying each of its
-- fields went from nothing to something -- which is true, useless,
-- and buries the changes that are decisions under the ones that
-- are just the record existing. What a record started as is the
-- record; what it became is the history.
do $$
declare
  t text;
begin
  foreach t in array array[
    'service_jobs', 'invoices', 'accounts', 'commitments',
    'contacts', 'organisations', 'approval_rules'
  ] loop
    execute format('drop trigger if exists %I on public.%I',
                   'record_change_' || t, t);
    execute format(
      'create trigger %I after update or delete on public.%I'
      ' for each row execute function app.note_record_change()',
      'record_change_' || t, t);
  end loop;
end
$$;

-- Except organisations, whose own delete is the cascade the DELETE
-- branch guards against. Replaced with update only, so a rename is
-- recorded and a removal is not attempted.
drop trigger if exists record_change_organisations on public.organisations;
create trigger record_change_organisations
  after update on public.organisations
  for each row execute function app.note_record_change();

-- Which reagents a placement consumes.
--
-- Its own trigger because the table has no id column -- it is keyed
-- on (org_id, item_id, machine_id) -- and because the interesting
-- fact is not a field changing but a link appearing or going away.
-- A reagent quietly unlinked from a placement makes that placement
-- unmeasurable, which is indistinguishable on the screen from one
-- that was never linked.
create or replace function app.note_reagent_link()
returns trigger
language plpgsql
security definer
set search_path = public, pg_catalog
as $$
declare
  r      record := coalesce(new, old);
  machine text;
  sku     text;
begin
  if tg_op = 'DELETE'
     and not exists (select 1 from public.organisations
                      where id = r.org_id) then
    -- The organisation is going. See 0026: a history row pointing
    -- at it would fail on the foreign key and take the delete with
    -- it.
    return r;
  end if;

  select m.machine_key into machine
    from public.machines m where m.id = r.machine_id;
  select i.sku into sku
    from public.items i where i.id = r.item_id;

  insert into public.record_changes
    (org_id, table_name, record_id, record_label, field,
     was, became, changed_by)
  values
    (r.org_id, 'item_machines', r.machine_id,
     coalesce(machine, r.machine_id::text), 'reagent',
     case when tg_op = 'DELETE' then coalesce(sku, r.item_id::text) end,
     case when tg_op = 'INSERT' then coalesce(sku, r.item_id::text) end,
     auth.uid());
  return r;
end;
$$;

create trigger record_change_item_machines
  after insert or delete on public.item_machines
  for each row execute function app.note_reagent_link();

comment on function app.note_reagent_link() is
  'A reagent linked to or unlinked from a placement. Separate from '
  'the generic trigger because item_machines has no id column and '
  'because the fact worth recording is the link appearing or going '
  'away, not a field changing. A reagent quietly unlinked makes a '
  'placement unmeasurable, which looks on screen exactly like one '
  'that was never linked.';
