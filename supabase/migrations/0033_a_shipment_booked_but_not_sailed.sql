-- A shipment that is booked and has not sailed had nowhere to sit.
--
-- The statuses were in_transit, arrived, cleared and closed, and the
-- form offered a fifth called "draft" that the constraint refused.
-- So "Not shipped yet" on the Book a shipment screen failed with
-- "one of those values is not one this app allows", and the only
-- honest alternative was to call a shipment in transit before it had
-- moved.
--
-- The gap is real, not a form bug. A supplier confirms, a container
-- is booked, the money is committed and the goods have not left. For
-- an importer that is weeks, and it is the period in which an
-- ordering decision is most likely to be made twice -- because the
-- first order is invisible on every screen that asks what is coming.
--
-- "booked" rather than "draft": a draft is an unfinished record, and
-- this is a finished record of a thing that has not happened yet.
-- The two read the same on a screen and mean opposite things to the
-- person deciding whether to order more.

alter table public.shipments
  drop constraint if exists shipments_status_check;

alter table public.shipments
  add constraint shipments_status_check
  check (status in ('booked', 'in_transit', 'arrived', 'cleared',
                    'closed'));

comment on column public.shipments.status is
  'booked: confirmed, not sailed -- the money is committed and the '
  'goods have not left. in_transit, arrived, cleared, closed follow. '
  'Everything but closed counts as open, so a booked shipment shows '
  'on the screens that ask what is coming.';

-- An order can be received onto a booked shipment too.
--
-- Not because goods arrive before they sail, but because the
-- shipment is chosen when the order is allocated to it, which
-- happens at booking. Leaving 'booked' out here would mean a
-- shipment could be created and then not appear in the list of
-- shipments to receive against, which is the one list it exists
-- for.
create or replace view public.shipment_for_order
with (security_invoker = true) as
  select po.org_id,
         po.id                                   as po_id,
         po.po_number,
         s.id                                    as shipment_id,
         s.reference,
         s.status,
         s.mode,
         s.eta,
         (so.po_id is not null)                  as already_carrying
    from public.purchase_orders po
    join public.shipments s on s.org_id = po.org_id
    left join public.shipment_orders so
           on so.shipment_id = s.id and so.po_id = po.id
   where s.status <> 'closed'
     and (so.po_id is not null
          or s.supplier_id is null
          or po.supplier_id is null
          or s.supplier_id = po.supplier_id);

comment on view public.shipment_for_order is
  'The shipments an order can sensibly be received onto. Receiving '
  'one supplier''s goods onto another''s shipment allocated the wrong '
  'freight to the wrong inventory, silently. Open means anything but '
  'closed, so a newly booked shipment appears rather than being '
  'created and then hidden from the one list it exists for.';
