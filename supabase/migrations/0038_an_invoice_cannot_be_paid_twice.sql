-- An invoice could be settled twice over.
--
-- take_payment checks what an invoice still owes before allocating
-- against it, and read that figure without holding anything. Two
-- payments arriving together both read 100,000 outstanding, both
-- found their 100,000 allowable, and both wrote it. Each
-- transaction was correct at the moment it looked.
--
-- What the business sees afterwards is a credit that does not
-- exist. Somebody chases a customer who has paid, or stops chasing
-- one who has not, and the ageing book -- which is the screen this
-- product exists to make trustworthy -- is wrong in a way nothing
-- reports.
--
-- engine/operations.py now takes an advisory lock on the invoice
-- before reading what it owes, which is the mechanism. This is the
-- control: it holds when the code above it is wrong, and it catches
-- the other shape the lock does not -- a second payment months
-- later, allocated by hand or by an import, that takes an already
-- settled invoice past its total.

create or replace function app.payments_cannot_exceed_the_invoice()
returns trigger
language plpgsql
-- security definer so the sum sees every allocation against the
-- invoice. Read through the caller's policies, an allocation made
-- at a branch they cannot see would be invisible to the sum and
-- the check would pass on a figure that is too low.
security definer
set search_path = public, pg_catalog
as $$
declare
  billed    numeric;
  allocated numeric;
  no        text;
begin
  select i.amount, i.invoice_no into billed, no
    from public.invoices i where i.id = new.invoice_id;
  if billed is null then
    return new;
  end if;

  select coalesce(sum(a.amount), 0) into allocated
    from public.payment_allocations a
   where a.invoice_id = new.invoice_id;

  -- A hundredth, because money here is numeric(18,2) and a
  -- rounding of a half-paisa should not refuse a settlement.
  if allocated > billed + 0.01 then
    raise exception
      'Invoice % is for %, and % has now been allocated against it. '
      'Overpaying one invoice hides the credit owed back.',
      no, billed, allocated
      using errcode = 'check_violation';
  end if;
  return new;
end;
$$;

-- After, not before: the row being checked has to be in the sum,
-- and a BEFORE trigger would have to add it by hand and get the
-- arithmetic right in two places.
create constraint trigger payments_cannot_exceed_the_invoice
  after insert or update on public.payment_allocations
  deferrable initially immediate
  for each row
  execute function app.payments_cannot_exceed_the_invoice();

comment on function app.payments_cannot_exceed_the_invoice() is
  'Refuses an allocation that takes an invoice past what it is for. '
  'The advisory lock in take_payment is what makes two simultaneous '
  'payments queue; this is what holds when something writes an '
  'allocation without taking it.';
