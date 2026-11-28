-- An invoice and the stock it is for were two unrelated things.
--
-- An invoice was a header: a customer, a date and an amount. A sale
-- was a row in the stock ledger with reason 'sale'. Nothing joined
-- them. So the book could say 4,000,000 invoiced and the shelf could
-- say nothing left the building, and both were internally
-- consistent. You could invoice goods you never shipped, ship goods
-- you never invoiced, and no report in the product would notice
-- either.
--
-- For an importer that is not a tidiness problem. The two questions
-- the business turns on -- what did we actually make on that order,
-- and is the stock figure real -- both need the join. Margin needs
-- the sale price against the landed cost of the specific units that
-- left. Stock accuracy needs every departure to have a reason that
-- somebody signed.
--
-- So: a line on an invoice IS the sale. It carries the movement that
-- took the stock off the shelf, and the two are written together or
-- neither is.
--
-- Additive on purpose. Invoices already here came in from a workbook
-- as headers with totals, and they stay valid: a header with no
-- lines is an invoice whose detail was never captured, not an error.
-- What it loses is the margin figure, and the view below says so in
-- those words rather than reporting a margin of a hundred per cent.

create table public.invoice_lines (
  id          uuid primary key default gen_random_uuid(),
  org_id      uuid not null references public.organisations (id)
                   on delete cascade,
  invoice_id  uuid not null references public.invoices (id)
                   on delete cascade,
  item_id     uuid not null references public.items (id),
  location_id uuid not null references public.locations (id),

  qty         numeric(18,4) not null check (qty > 0),
  unit_price  numeric(18,4) not null check (unit_price >= 0),
  -- A discount given on the line, as money rather than a percentage.
  -- Percentages are how a 5% that was meant to be 5 rupees becomes a
  -- rounding argument three months later.
  discount    numeric(18,2) not null default 0 check (discount >= 0),

  -- The stock that left, for this line. Not nullable: a line with no
  -- movement is the thing this table exists to make impossible.
  movement_id uuid not null references public.stock_movement (id),

  note        text,
  created_at  timestamptz not null default clock_timestamp(),
  created_by  uuid references auth.users (id) default auth.uid()
);

-- Each movement belongs to one line. Without this, a correction that
-- re-pointed a line at an existing movement would sell the same
-- units twice and the ledger would still add up.
create unique index invoice_lines_one_movement_idx
  on public.invoice_lines (movement_id);

create index invoice_lines_invoice_idx
  on public.invoice_lines (invoice_id);
create index invoice_lines_item_idx
  on public.invoice_lines (org_id, item_id);

comment on table public.invoice_lines is
  'A line on an invoice, and the stock movement that took those '
  'units off the shelf. Written together or neither. A header with '
  'no lines is an invoice imported as a total -- valid, but it '
  'cannot carry a margin.';

alter table public.invoice_lines enable row level security;

create policy il_read on public.invoice_lines for select
  using (org_id in (select app.org_ids())
         and (select app.can_see_location(org_id, location_id)));
create policy il_write on public.invoice_lines for insert
  with check (org_id in (select app.org_ids())
              and (select app.has_role(org_id,
                     array['owner', 'manager', 'staff', 'accountant']))
              and (select app.can_see_location(org_id, location_id)));
-- No update and no delete. A line is a sale that happened. The fix
-- for a wrong one is a credit note, which is a return_in movement
-- and a line of its own, so both stay visible.

-- What an invoice is actually worth, and what it cost to supply.
--
-- The cost is the landed cost of the item at the time of reading,
-- not at the time of sale. That is a known approximation and it is
-- named here rather than buried: a proper cost-at-sale needs the
-- costing layer to snapshot a unit cost onto each movement, which is
-- the next piece of work and not this one. For an importer whose
-- landed cost moves with each consignment, the approximation is
-- closest right after a shipment lands and drifts until the next.
create view public.invoice_margin
with (security_invoker = true) as
  select i.org_id,
         i.id                                    as invoice_id,
         i.invoice_no,
         i.invoice_date,
         i.customer_id,
         i.amount                                as invoiced,
         count(l.id)                             as lines,
         coalesce(sum(l.qty * l.unit_price - l.discount), 0)
                                                 as line_revenue,
         coalesce(sum(l.qty * coalesce(c.avg_unit_cost, 0)), 0)
                                                 as line_cost,
         coalesce(sum(l.qty * l.unit_price - l.discount), 0)
           - coalesce(sum(l.qty * coalesce(c.avg_unit_cost, 0)), 0)
                                                 as margin,
         -- Whether that margin means anything. Three ways it may
         -- not, and they are different problems with different
         -- fixes, so they are not collapsed into one flag.
         case
           when count(l.id) = 0 then
             'no lines — this invoice came in as a total, so what it '
             'cost to supply is not recorded'
           when bool_or(c.avg_unit_cost is null) then
             'an item on it has never been received at a cost, so '
             'part of the cost side is missing'
           when bool_or(coalesce(c.provisional, false)) then
             'a landed cost on it is still provisional, so the '
             'margin will move when the charges land'
           when abs(i.amount
                    - coalesce(sum(l.qty * l.unit_price - l.discount), 0))
                > 0.01 then
             'the header total and the lines disagree'
           else null
         end                                     as why_rough
    from public.invoices i
    left join public.invoice_lines l on l.invoice_id = i.id
    left join public.item_cost     c on c.item_id = l.item_id
   group by i.org_id, i.id, i.invoice_no, i.invoice_date,
            i.customer_id, i.amount;

comment on view public.invoice_margin is
  'Revenue and cost per invoice, with why_rough naming the reason '
  'the margin is not to be trusted when there is one -- rather than '
  'reporting a hundred per cent margin on an invoice whose cost side '
  'is simply absent.';

-- Stock that left with no invoice behind it.
--
-- A sale movement with no line pointing at it is revenue that was
-- never billed, or a sample, or a consignment -- all three happen,
-- and the business should be able to see which. Nothing in the
-- product could show this before, because there was no link to be
-- missing.
create view public.sold_not_invoiced
with (security_invoker = true) as
  select m.org_id,
         m.id        as movement_id,
         it.sku,
         l.code      as branch,
         -m.qty      as qty,
         m.occurred_at,
         m.note,
         -m.qty * coalesce(c.avg_unit_cost, 0) as at_cost
    from public.stock_movement m
    join public.items     it on it.id = m.item_id
    join public.locations l  on l.id = m.location_id
    left join public.item_cost c on c.item_id = m.item_id
    left join public.invoice_lines il on il.movement_id = m.id
   where m.reason = 'sale'
     and il.id is null;

comment on view public.sold_not_invoiced is
  'Stock that left as a sale with no invoice line behind it: '
  'unbilled revenue, a sample or a consignment. Which of the three '
  'is a question only the business can answer, but it could not '
  'previously be asked.';
