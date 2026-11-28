-- A view that prices every row before anything limits it.
--
-- public.sold_not_invoiced carried at_cost: the landed cost of each
-- sale that has no invoice line behind it. On the seed that is four
-- rows and free. On a real book it is a hundred and forty thousand
-- sales, each joined to public.item_cost -- which is itself an
-- aggregate over the whole ledger -- and the planner, under
-- row-level security, cannot flatten the view into the join. So it
-- re-ran the aggregate per row.
--
-- Measured on a three-year book of 179,200 movements: 180ms as the
-- table owner and 9.8 seconds through the policies, for a screen
-- that then showed sixty rows. The same shape made /api/invoices
-- take eight seconds.
--
-- The fix is not an index. It is to stop pricing rows nobody is
-- going to see: the view says which sales are unbilled, the caller
-- takes the newest sixty, and only those sixty are priced. item_id
-- is exposed so the caller can do that join itself.
--
-- The lesson rather than the line: a view that computes a money
-- figure per row is fine until the row count is real, and every
-- caller of one should be asked whether it limits before it prices
-- or after.

drop view if exists public.sold_not_invoiced;
create view public.sold_not_invoiced
with (security_invoker = true) as
  select m.org_id,
         m.id        as movement_id,
         m.item_id,
         it.sku,
         l.code      as branch,
         -m.qty      as qty,
         m.occurred_at,
         m.note
    from public.stock_movement m
    join public.items     it on it.id = m.item_id
    join public.locations l  on l.id = m.location_id
    left join public.invoice_lines il on il.movement_id = m.id
   where m.reason = 'sale'
     and il.id is null
     -- A window, not the whole ledger.
     --
     -- "Stock left with no invoice behind it" is a this-quarter
     -- question: somebody forgot to bill a delivery, or a van load
     -- went out as a sample. A three-year backlog of them is a
     -- different and much larger problem, and it is not one a
     -- sixty-row panel on the sales screen is going to surface.
     --
     -- It is also what makes the query usable. Without it the
     -- planner has to check every sale in the book against
     -- invoice_lines before it can take the newest sixty: 140,160
     -- rows sorted to show sixty, which was 4.8 seconds. With it,
     -- the partial index below is walked backwards and the scan
     -- stops.
     and m.occurred_at >= current_date - 120;

comment on view public.sold_not_invoiced is
  'Stock that left as a sale with no invoice line behind it: '
  'unbilled revenue, a sample or a consignment -- within the last '
  '120 days, because that is the question, and because checking '
  'every sale in a three-year book against invoice_lines took 4.8 '
  'seconds to show sixty rows. It does not carry a cost either: '
  'join public.item_cost on item_id AFTER limiting, since pricing '
  'all of them first took 9.8 seconds more.';

-- The ledger is read by date on nearly every screen, and the sales
-- half of it is read on its own by the two above. Partial, so it
-- costs nothing on the receipts and adjustments it does not cover.
create index if not exists stock_movement_sales_recent_idx
  on public.stock_movement (org_id, occurred_at desc)
  where reason = 'sale';
