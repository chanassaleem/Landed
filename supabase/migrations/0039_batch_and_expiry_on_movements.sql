-- Migration 0039: batch and expiry tracking on stock movements
--
-- The grn_lines table already carries batch and expiry_date, and the
-- receive() function already accepts them.  But the trigger that posts
-- a movement from a GRN line does not copy them onto the movement row,
-- so the stock-on-hand view cannot break down by batch, and nothing in
-- the system can alert on expiry without joining back to grn_lines --
-- which only works for receipts, not for adjustments or transfers that
-- might also carry batch identity.
--
-- This migration:
--   1. Adds batch_number and expiry_date to stock_movement
--   2. Updates the trigger to pass them through from grn_lines
--   3. Backfills existing movements from the GRN lines that created them
--   4. Creates a stock_on_hand_by_batch view
--   5. Creates an expiry_alert view

-- ------------------------------------------------ 1. new columns

alter table public.stock_movement
  add column batch_number text,
  add column expiry_date  date;

comment on column public.stock_movement.batch_number is
  'Supplier or internal batch identifier. Nullable -- not all stock is batch-tracked.';
comment on column public.stock_movement.expiry_date is
  'When this batch expires. Nullable -- not all items expire.';

-- Index for the by-batch view and for expiry queries.
create index ix_movement_batch
  on public.stock_movement (org_id, item_id, location_id, batch_number)
  where batch_number is not null;

create index ix_movement_expiry
  on public.stock_movement (org_id, expiry_date)
  where expiry_date is not null;


-- ------------------------------------------------ 2. updated trigger

create or replace function app.grn_line_posts_movement()
returns trigger
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
  grn public.goods_receipts%rowtype;
begin
  select * into grn from public.goods_receipts where id = new.grn_id;

  insert into public.stock_movement
    (org_id, location_id, item_id, qty, unit_cost, reason,
     source_type, source_id, occurred_at, created_by,
     batch_number, expiry_date)
  values
    (new.org_id, grn.location_id, new.item_id, new.qty,
     new.unit_price * new.fx_rate, 'grn',
     'grn_line', new.id, grn.received_at::timestamptz, grn.created_by,
     new.batch, new.expiry_date);

  return new;
end;
$$;


-- ------------------------------------------------ 3. backfill from grn_lines

-- Movements posted by the old trigger have source_type = 'grn_line'
-- and source_id pointing at the grn_lines row.  Copy the batch and
-- expiry from there.

alter table public.stock_movement
  disable trigger stock_movement_no_update;

update public.stock_movement m
   set batch_number = g.batch,
       expiry_date  = g.expiry_date
  from public.grn_lines g
 where m.source_type = 'grn_line'
   and m.source_id   = g.id
   and (g.batch is not null or g.expiry_date is not null)
   and (m.batch_number is distinct from g.batch
        or m.expiry_date is distinct from g.expiry_date);

alter table public.stock_movement
  enable trigger stock_movement_no_update;


-- ------------------------------------------------ 4. stock on hand by batch

create view public.stock_on_hand_by_batch
with (security_invoker = true) as
  select org_id, location_id, item_id,
         batch_number,
         expiry_date,
         sum(qty)             as on_hand,
         max(occurred_at)     as last_movement_at
    from public.stock_movement
   where batch_number is not null
   group by org_id, location_id, item_id, batch_number, expiry_date
  having sum(qty) <> 0;


-- ------------------------------------------------ 5. expiry alert view

-- Shows every item-location-batch that has stock on hand and an expiry
-- date, ordered by urgency.  The consuming code can filter by a
-- threshold (e.g. where days_to_expiry <= 90).

create view public.expiry_alert
with (security_invoker = true) as
  select org_id, location_id, item_id,
         batch_number,
         expiry_date,
         sum(qty)                                  as on_hand,
         expiry_date - current_date                as days_to_expiry,
         case
           when expiry_date <= current_date       then 'expired'
           when expiry_date <= current_date + 30  then 'critical'
           when expiry_date <= current_date + 90  then 'warning'
           else 'ok'
         end                                       as urgency
    from public.stock_movement
   where expiry_date is not null
   group by org_id, location_id, item_id, batch_number, expiry_date
  having sum(qty) > 0
   order by expiry_date;
