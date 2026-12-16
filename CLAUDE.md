# Working on Landed

Read this before anything else. It is the handover: what the product
is, how to get it running, the conventions that are not obvious from
the code, and the decisions that should not be re-litigated.

Written for a Claude session picking this up cold.

---

## What it is

Working-capital software for importers: what to reorder, when, and
whether you can afford it, with the real landed cost counted —
freight, duty, clearing, inland transport, bank charges, each
apportioned on the right basis. Built first for medical device
importers in Pakistan.

`README.md` has the product argument and the layout. This file has
everything else.

Owner: Anas (Muhammad Anas Saleem), Rawalpindi. Repo
`chanassaleem/Landed`. Deployed at `landed-wvsm.onrender.com`,
Supabase project `hyqutwoymrepdxqouyru`.

---

## Getting it running

### Postgres

A local Postgres is needed for most of the suite. It does not
survive a container restart, so expect to start it every session:

```bash
sudo service postgresql start          # or:
sudo -u postgres /usr/lib/postgresql/16/bin/pg_ctl \
    -D /var/lib/postgresql/16/main -l /tmp/pg.log start
pg_isready
```

Password is `postgres`. The test DSN the whole suite expects:

```
LANDED_TEST_DSN=postgres://postgres:postgres@localhost:5432/landed
```

### The suite

```bash
LANDED_TEST_DSN='postgres://postgres:postgres@localhost:5432/landed' \
    python -m pytest -q
```

Takes about seven minutes. Run it in the background and come back.
`-m "not slow"` skips the real-sized-book timing pass (about a
minute of that total) when iterating.

### Looking at it in a browser

```bash
DATABASE_URL='postgres://postgres:postgres@localhost:5432/landed' \
SUPABASE_URL='https://dev.invalid' SUPABASE_ANON_KEY='dev-anon-key' \
    python tools/dev_server.py 8099
```

Needs ~30 seconds to seed before it answers. It signs itself in as
`owner@seed.test`; a Playwright script reaches it by POSTing to
`/auth/sign-in` with that email and any password.

### Migrations

```bash
DATABASE_URL='<dsn>' python tools/migrate.py status
DATABASE_URL='<dsn>' python tools/migrate.py apply
```

Applying the `.sql` files directly with `psql` also works and is
what the test fixtures do — but then `public.schema_migrations`
does not exist, which is why `/health/book` reports that one
reading as unreadable on a test database. That is correct
behaviour, not a bug to chase.

### Verifying a backup

```bash
DATABASE_URL='<dsn>' python tools/restore_check.py
```

Runs in CI on every commit. `docs/RUNBOOK.md` explains what it
checks and why each check is there.

---

## Conventions that are not obvious from the code

**Controls live in the schema, not the application.** Maker-checker,
the last-owner guard, the over-allocation refusal, the append-only
ledger. Not ideology: each has more than one route to it, and
guarding one route is guarding neither. The maker-checker case
proved it — the two UPDATE policies on `memberships` are OR'd, so a
maker reaches their own row through the withdraw policy and only
the check constraint stops them.

**The ledger is append-only.** `stock_movement` refuses UPDATE and
DELETE. The fix for a wrong row is a reversal that stays visible.
The one exemption is the cascade when an organisation is deleted,
and it is narrow: a row may go only while its own organisation is
already gone.

**Master data is correctable; events are not.** A customer or an
item describes something that *is*, so you fix the description. A
payment, a movement, a cash reading describe something that
*happened*. `RECORDS` in `web/app.py` marks the correctable ones
with `"correctable": True`.

**Blank, not zero, where a figure is unknown.** Zero margin and
unknown margin are different facts. Where a figure cannot be
trusted the screen says which of several reasons, in words.

**A field a percentage formatter reads holds a share.** `0.932`,
not `93.2`, and named `margin_share` rather than `margin_pct`.
`tests/test_invoice_lines.py` walks the `pct` columns to hold this.

**Pakistani payroll and tax rates change with each Finance Act and
are after any model's knowledge cutoff.** Every figure comes from a
current web source and is cited in the code beside it. Never from
memory.

**Writing something that monitors or logs must never be able to
break what it watches.** `_note_sign_in` swallows every failure;
each `/health/book` probe runs in its own savepoint.

---

## How tests are written here

Every test is checked against the old code before the fix, and then
the code is **mutated to prove the test bites**. This has found four
tests of mine that could not fail, including an entire recovery-test
file that was seven tests passing for the wrong reason.

It is slow and it is the only reason the count means anything. Keep
doing it. The pattern:

```bash
cp engine/thing.py /tmp/t.bak
# break the exact behaviour the test is for
python -m pytest tests/test_thing.py -q   # must FAIL
cp /tmp/t.bak engine/thing.py
python -m pytest tests/test_thing.py -q   # must PASS
```

A test that passes both ways is not a test.

**Browser work is driven, not reasoned about.** `playwright` against
the dev server, at 1280px/1440px and 390px, in both themes, checking
for overflow and console errors. Several real bugs were only visible
this way — a button rendered as a 1,194px slab, a label grid reading
"BRANCHKHI", a four-column grid where the fourth column was one
character wide.

---

## Decisions — do not re-litigate these

**One user, one organisation, many branches.** Anas's call.
Enforced by a partial unique index in migration 0016, partial on
status so a suspended person has not used up their one.

**The Delivery Hub Prototype repo is OpsTeam property.** Design and
styles may be taken from it; code may not. Do not open it.

**Landed is not becoming an accounting platform.** See
`docs/WHY-NOT-ACCOUNTING.md`, which names the line in both
directions. Two tests hold it: the document must keep the review's
condition on it, and `web/app.py` must keep not having a journal
endpoint. Books reconciles; it does not post.

**Suspension, not deletion, for access.** Deleting a membership
unnames every change that person made, because the membership is
where the email lives. `?forget=yes` still deletes, for a
request-to-be-forgotten, and says how many changes it will unname
first.

**Honest "not built" over a half-built feature.** The Settings
screen lists eight access controls with three marked not built,
each with a reason. A sign-in that looks like SSO and is not is
worse than saying no.

**Never ask the user for a password, and never sign in to the
production site.** Anas has volunteered a live credential in chat
before; the right answer is to decline and tell him to rotate it.

---

## The performance lesson

Worth stating as a rule, because it will recur.

**Limit before you price.** A view that computes a money figure per
row is fine until the row count is real. Under row-level security
the planner cannot flatten a view into the join around it, so it
re-runs the aggregate once per row: `sold_not_invoiced` took 180ms
as the table owner and **9.8 seconds through the policies** to show
sixty rows.

Also **bound an "outstanding" question to a window**, for the same
reason. Neither is an index, and an index would not have helped.

`tools/big_book.py` builds a three-year book (179,200 movements) in
about six seconds. Use it before claiming anything about speed.
`tests/test_a_real_sized_book.py` holds budgets that catch a
regression into seconds.

---

## State of the build

All twenty-nine items across the fifth external review's three gates
are answered: twenty-eight built, one decided against.

**What is not done, in the order it matters:**

1. **Migrations 0026–0038 are not applied on Supabase.** Everything
   from Gate 2 onward is in the repository and nowhere a user can
   reach. This is Anas's to run and blocks everything.
2. **Nobody outside the build has used it.** The fifth review's
   module-by-module testing plan has not run. This is the only
   thing that finds the class of problem testing from inside
   cannot.
3. **Six tables can only be filled by spreadsheet import** —
   `accounts`, `demand_history`, `marketing_spend`,
   `equity_movements`, `contacts`, `field_definitions`. Books,
   Demand and Intelligence cannot be used without going back to the
   workbook.
4. **An invite is a row and no email is sent.**
5. **Stock sends 1.8 MB and Sales 1.28 MB** — a poor trade on a
   phone on a slow connection. Needs a decision, not a fix.
6. **Today takes 2.0s, Stock 1.0s.** Measured, budgeted, not
   urgent.
7. **No SSO, no enforced MFA, no IP allow-list** — documented as
   not built.
8. **No billing.** Every module is on trial for every account.

**Recommended next step: stop building.** Twenty-nine review items
are closed and the thirtieth — whether any of it is usable by
somebody who did not build it — has not been asked once. Apply the
migrations, then run one real person through the Receiving screen
with a real container and no help.

---

## Working with Anas

- He pushes himself and expects the same; he will say "continue"
  and mean it. Work unattended when told to, and report what was
  decided rather than asking.
- He has asked for modern, professional UI — not default-looking.
  The existing CSS is a real design system; match it rather than
  inventing.
- He is not a native English speaker and writes quickly. Read
  intent, not spelling.
- Every commit here is pushed. He reads the commit messages, so
  write them as the record: what was wrong, why it mattered, what
  the fix was, and what was found on the way.
