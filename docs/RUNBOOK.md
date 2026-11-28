# Running Landed

What to watch, what each thing means, and what to do about it.

Written to be read at two in the morning by somebody who did not
build this, so every alarm below says what it means in the
business rather than in the code, and every one has a next step.

---

## The three health checks

| Endpoint | Answers | Alert on |
|---|---|---|
| `/health` | Is the process up? | Non-200, or no answer |
| `/health/supabase` | Is the database reachable, and are its policies on? | Non-200 |
| `/health/book` | Is the book in a state somebody should be told about? | `watch` is not empty |

They are separate on purpose. `/health` answers when Postgres is
unreachable, so the platform keeps the instance alive long enough
for somebody to read why. Point the platform's own health check at
`/health` and nothing else: an instance that gets restarted because
the database is slow comes back to a database that is still slow,
with a cold pool.

### `/health/supabase` — the one that matters most

It reads a protected table as a user who belongs to no
organisation and expects to be told nothing.

A Postgres with row-level security switched off answers every
ordinary health check perfectly while serving every tenant's rows
to anyone who asks. Nothing about it looks broken. That is why
this probe exists and why it is worth paging on.

**If it fails with `rls_off`:** stop. Take the application
offline before investigating. Every request being served while
that is true may be serving the wrong customer's data.

### `/health/book` — the quiet failures

Nothing is down, every request returns 200, and a figure has been
wrong since Tuesday. Each reading is normal at zero and worth a
look above its line.

| Reading | Above the line means | Do this |
|---|---|---|
| `migrations_applied` | A deploy did not run its migrations | `DATABASE_URL=… python tools/migrate.py apply`. It shows up here before it shows up as a missing column on somebody's screen |
| `approvals_waiting` | Held actions nobody has decided | Ask who the approvers are. A queue that grows means the threshold is too low or they have stopped looking, and both end with people working around it |
| `approvals_stale` | Something has waited three days | Somebody is blocked and has probably stopped waiting. Find the request on **Waiting** and either release it or turn it down with a reason |
| `stocktakes_open` | A count was left open two days ago | Nothing it holds has reached the stock figure, so the shelf and the book have been disagreeing since it started. Post it or abandon it on **Stocktake** |
| `provisional_costs` | Shipments whose charges were never entered | Every margin on those items is a guess. **Landing** lists which charge is missing on which shipment |
| `negative_shelves` | A line is below zero | Always a missing receipt. Every figure derived from that line is wrong until it is found. **Checks** names the line |
| `unbilled_sales` | Stock left with no invoice behind it | Some is samples; the rest is revenue nobody billed. The panel is at the foot of **Sales** |
| `sign_ins_refused_today` | Refused sign-ins | A handful is people mistyping. Twenty against one address is somebody guessing — look at **What happened**, filtered to access |

A reading over its line is **not** an outage. `/health/book`
answers 200 either way. A monitor that restarts the process
because a stocktake was left open is worse than no monitor.

---

## Backups

Supabase takes them. That is not the same as having them.

```
DATABASE_URL='<the session pooler string>' python tools/restore_check.py
```

It dumps the database, restores it into a scratch database beside
the original, compares the two, and removes the scratch. It never
writes to the source. Exit code 0 means the restore came back
whole.

**Run it monthly, and after any schema change big enough to
discuss.** It takes seconds on a small book and a few minutes on
a large one.

What it checks, and why each one:

- **every row** — the obvious half
- **the policies** — restored without them, the database answers
  every query perfectly and serves one customer's rows to another
- **the grants** — restored without them, it denies everything,
  which is safe and indistinguishable from a healthy restore
  until somebody tries to sign in
- **views, triggers and functions** — half the rules in this
  product are one of those. The append-only ledger, the
  maker-checker constraint, the last-owner guard. A restore with
  the tables and none of them is a database with no rules
- **a stranger sees nothing** — the check a row count cannot make

Both the policy failure and the grant failure were found by
writing that script. The first version passed `--no-privileges`
to `pg_dump`, which makes a tidier dump and a useless restore.

### Actually restoring

1. Take the application down. A half-restored database serving
   requests is worse than one serving none.
2. Restore into a **new** database, never over the live one. If
   the backup turns out to be wrong you want both.
3. Run `tools/restore_check.py` against the restored copy before
   pointing anything at it.
4. Run `python tools/migrate.py status` — a backup taken before
   the last deploy is a schema behind.
5. Point the application at it and sign in before telling anybody
   it is back.

---

## What the logs will not tell you

Deliberate, and worth knowing:

- **No request bodies are logged.** A log line carrying an invoice
  is a copy of the customer's book in a place with none of its
  access rules.
- **Sign-in addresses are truncated** to a network before they are
  stored. Enough to notice two cities in an hour, not enough to be
  a location history.
- **The audit cannot be edited or deleted** — not by an owner, not
  by whoever is running the server. If you need to know what
  happened, **What happened** is the record, and it is the only
  one.

---

## When somebody says a number is wrong

In this order, because it is the order that finds it fastest:

1. **Checks** — a blocking data fault beats any amount of
   arithmetic. A line with no cost, a negative shelf, a duplicate
   customer.
2. **What happened** — filter to the record. Somebody changed it,
   and the history says who and what it was before.
3. **Landing** — if the figure is a margin or a stock value, a
   charge that reached no goods moves it.
4. The ledger is append-only, so the number was never edited. It
   was derived from something that was.
