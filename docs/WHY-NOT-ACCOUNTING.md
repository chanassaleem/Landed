# Why Landed is not becoming an accounting platform

The fifth review's last item reads: *expand accounting only if
Landed is intended to be an accounting platform.* The condition is
the whole of it, and the answer is no.

Written down because the pressure to say yes is continuous and
always sounds reasonable. It arrives one field at a time.

## What is here now

The **Books** module reads a chart of accounts, a profit and loss,
a balance sheet, and a cash flow derived from both rather than
typed in. It runs three reconciliations: the trial balance, the
stock figure, and the movements behind it. If the stock on Books
and the stock on the Stock screen disagree, one of them is wrong
and Books says so.

That is not bookkeeping. It is a **check on whether the rest of
the product is telling the truth**, phrased in the only language
that can settle it. An importer deciding whether to bring in a
container is not reading a balance sheet; they are reading cover,
landed cost and the ageing book. Books exists so those three can
be trusted, and for no other reason.

## What expanding it would mean

Not a bigger screen. A different product, with a different
obligation:

- **Journals and posting rules.** A general ledger a person can
  post to directly is a ledger the rest of the product can no
  longer derive anything from. Every figure here is computed from
  movements; a manual journal is a figure that is not, and the
  reconciliations above stop being able to find anything.
- **Period close and lock.** Which means reversals, prior-period
  adjustments, and a closed period somebody has to reopen. Every
  one of those is a workflow with a control attached.
- **Tax.** Pakistani sales tax, withholding at source, filing
  schedules that change with each Finance Act. Getting that wrong
  is not a wrong number on a screen; it is somebody's filing.
- **Statutory formats.** A balance sheet an auditor accepts is one
  that matches a prescribed layout, and the layout is the point.
- **Multi-currency revaluation**, consolidation, intercompany
  elimination.

Each is weeks, each has to be right rather than useful, and each
competes with the work that makes this product worth having.

## What it would cost the thing it is for

An importer in this market already has an accountant and already
has accounting software, usually something local, usually
unpleasant, and entirely adequate for producing a return. What
they do **not** have is anything that tells them the margin on a
line after freight and duty, or that money is standing still in
Lahore, or which placement has never paid for itself.

Landed is the second thing. A product that is both is a product
that is worse at both, because the ledger's constraints -- a
posting is immutable, a period is closed, a format is prescribed
-- fight the operational ones, where a cost is provisional until
the charges land and a stock figure should change the moment
somebody counts a shelf.

## Where the line is

Things that stay:

- the reconciliations, because they are how the rest is trusted
- the chart of accounts and the statements derived from movements
- the export, in the shape the import reads, so an accountant can
  take everything out

Things that do not get built here:

- posting journals by hand
- period close and lock
- tax calculation or filing
- statutory statement formats
- payroll beyond what the cash forecast needs

## What to do instead

Make the export better. An importer's accountant should be able to
take a month out of Landed and put it into whatever they use in
one step, and that is a far smaller piece of work than a general
ledger and worth more to the customer than one.

If a customer genuinely needs an accounting platform, the honest
answer is that this is not one and that integrating with theirs is
the thing to build.

---

**This is a decision, not a finding.** If the business the product
is for changes -- if Landed is sold to accountants rather than to
importers -- then the condition in the review is met and the
answer changes with it. Until then, an item on a review list that
says "only if" is answered by deciding, not by building.
