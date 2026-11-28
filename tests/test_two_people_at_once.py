"""Two people writing at the same moment.

Every one of these is a race that is correct in each transaction
taken alone. Two sales read the same on-hand figure, both find it
sufficient, both insert, and the shelf finishes negative with
nothing anywhere reporting a mistake -- because at the moment each
of them looked, it was right.

They are tested by actually running them at once, against a real
database, rather than by reading the code and reasoning that it is
fine. Reasoning that it is fine is how every one of these gets
written.

A note on what is being proved. The shape is: start N threads, let
them collide, and assert that the world afterwards is one the
business could have reached. Not that a particular one wins -- which
one wins is the operating system's business -- but that the losers
lose cleanly and the total is right.
"""

from __future__ import annotations

import os
import pathlib
import threading
import uuid

import pytest

psycopg = pytest.importorskip("psycopg")

DSN = os.environ.get("LANDED_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="LANDED_TEST_DSN not set")

ROOT = pathlib.Path(__file__).resolve().parent.parent
OWNER = uuid.uuid4()


@pytest.fixture
def world():
    """A small book, and a way to act in it as the owner."""
    import contextlib

    con = psycopg.connect(DSN, autocommit=True)
    for s in ("public", "app", "auth"):
        con.execute(f"drop schema if exists {s} cascade")
    con.execute("create schema public")
    for path in [ROOT / "supabase" / "tests" / "00_supabase_shim.sql",
                 *sorted((ROOT / "supabase" / "migrations")
                         .glob("*.sql"))]:
        con.execute(path.read_text())
    con.execute("insert into auth.users (id, email)"
                " values (%s, 'race@test')", (OWNER,))
    con.execute("insert into public.organisations (name, created_by)"
                " values ('Race Co', %s)", (OWNER,))
    con.execute(
        "insert into public.locations (org_id, code, name)"
        " select id, 'KHI', 'Karachi' from public.organisations")
    con.execute(
        "insert into public.customers (org_id, code, name,"
        " payment_terms_days) select id, 'SHIFA', 'Shifa', 30"
        "  from public.organisations")
    con.execute(
        "insert into public.items (org_id, sku, description,"
        " lead_time_days) select id, 'RGT-1', 'Reagent', 30"
        "  from public.organisations")
    con.execute(
        "insert into public.stock_movement (org_id, item_id,"
        " location_id, qty, unit_cost, reason, occurred_at)"
        " select o.id, i.id, l.id, 100, 500, 'opening', current_date"
        "  from public.organisations o, public.items i,"
        "       public.locations l")

    @contextlib.contextmanager
    def acting():
        import json

        c = psycopg.connect(DSN, autocommit=True)
        try:
            with c.transaction():
                c.execute("set local role authenticated")
                c.execute(
                    "select set_config('request.jwt.claims', %s, true)",
                    (json.dumps({"sub": str(OWNER),
                                 "role": "authenticated"}),))
                yield c
        finally:
            c.close()

    yield acting, con
    con.close()


def race(what, n=2, timeout=40):
    """Run it n times at once and collect what came back.

    A barrier rather than just starting the threads: without it the
    first one is usually finished before the second connects, and
    the test passes by not racing.
    """
    gate = threading.Barrier(n)
    out = []
    lock = threading.Lock()

    def go(i):
        gate.wait()
        try:
            got = what(i)
        except Exception as exc:                     # noqa: BLE001
            got = exc
        with lock:
            out.append(got)

    threads = [threading.Thread(target=go, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=timeout)
    assert all(not t.is_alive() for t in threads), (
        "a thread never finished -- two transactions are deadlocked")
    return out


def won(out):
    return [o for o in out if not isinstance(o, Exception)]


def lost(out):
    return [o for o in out if isinstance(o, Exception)]


# ------------------------------------------------- the shelf


def test_two_sales_cannot_take_the_same_units(world):
    """100 on the shelf, two sales of 80 at once. Proven once
    before on a clean database: both committed and the ledger
    finished at -60."""
    acting, admin = world
    from engine.operations import record

    def sell(_i):
        with acting() as c:
            return record(c, "RGT-1", "KHI", "sale", 80)

    out = race(sell)
    assert len(won(out)) == 1, out
    assert len(lost(out)) == 1, out
    # 20, not 100: the loser waited on the lock, re-read the shelf
    # and found what the winner left. Which is the lock working --
    # a message naming 100 would mean it had read a stale figure.
    assert "only 20" in str(lost(out)[0])
    left = admin.execute("select sum(qty) from"
                         " public.stock_movement").fetchone()[0]
    assert float(left) == 20.0


def test_two_counts_reconcile_to_one_figure(world):
    """A count writes a delta against the figure it read. Two taken
    together each write a delta against the same starting figure
    and the shelf ends at neither number."""
    acting, admin = world
    from engine.operations import adjust

    def count(i):
        with acting() as c:
            return adjust(c, "RGT-1", "KHI", 60 if i == 0 else 40,
                          note=f"count {i}")

    race(count)
    left = float(admin.execute("select sum(qty) from"
                               " public.stock_movement").fetchone()[0])
    assert left in (60.0, 40.0), (
        f"the shelf finished at {left}, which is neither count")


def test_two_invoices_cannot_oversell_one_shelf(world):
    acting, admin = world
    from engine.operations import raise_invoice

    def bill(i):
        with acting() as c:
            return raise_invoice(
                c, "SHIFA", "KHI",
                [{"sku": "RGT-1", "qty": 80, "unit_price": 900}],
                invoice_no=f"INV-{i}")

    out = race(bill)
    assert len(won(out)) == 1, out
    left = float(admin.execute("select sum(qty) from"
                               " public.stock_movement").fetchone()[0])
    assert left == 20.0
    assert admin.execute("select count(*) from"
                         " public.invoice_lines").fetchone()[0] == 1
    assert admin.execute("select count(*) from"
                         " public.invoices").fetchone()[0] == 1, (
        "an invoice header landed with no lines under it")


def test_a_transfer_either_happens_at_both_ends_or_neither(world):
    acting, admin = world
    from engine.operations import transfer

    admin.execute(
        "insert into public.locations (org_id, code, name)"
        " select id, 'LHE', 'Lahore' from public.organisations")

    def move(_i):
        with acting() as c:
            return transfer(c, "RGT-1", "KHI", "LHE", 80)

    out = race(move)
    assert len(won(out)) == 1, out
    rows = admin.execute(
        "select l.code, sum(m.qty) from public.stock_movement m"
        "  join public.locations l on l.id = m.location_id"
        " group by l.code order by l.code").fetchall()
    by = {code: float(q) for code, q in rows}
    assert by == {"KHI": 20.0, "LHE": 80.0}, by


# ------------------------------------------------- the money


def test_two_payments_do_not_settle_one_invoice_twice(world):
    acting, admin = world
    from engine.operations import take_payment

    admin.execute(
        "insert into public.invoices (org_id, customer_id, location_id,"
        " invoice_no, invoice_date, due_date, amount, amount_paid)"
        " select o.id, c.id, l.id, 'INV-1', current_date - 40,"
        "        current_date - 10, 100000, 0"
        "  from public.organisations o, public.customers c,"
        "       public.locations l")

    def pay(i):
        with acting() as c:
            return take_payment(
                c, "SHIFA", 100000, reference=f"CHQ-{i}",
                allocate=[{"invoice": "INV-1", "amount": 100000}])

    out = race(pay)
    settled = float(admin.execute(
        "select coalesce(sum(amount), 0) from"
        " public.payment_allocations").fetchone()[0])
    assert settled <= 100000.0, (
        f"{settled:,.0f} was allocated against a 100,000 invoice")
    assert len(won(out)) >= 1, out


def test_the_same_request_twice_records_it_once(world):
    """A browser that retries a request whose reply was lost, or
    somebody pressing a button on a slow connection."""
    acting, admin = world
    from engine.operations import record

    def sell(_i):
        with acting() as c:
            return record(c, "RGT-1", "KHI", "sale", 5,
                          client_ref="the-same-press")

    race(sell, n=3)
    assert admin.execute(
        "select count(*) from public.stock_movement"
        " where reason = 'sale'").fetchone()[0] == 1


# ------------------------------------------- the second person


def test_two_people_cannot_both_release_one_held_action(world):
    """The second release would run the action a second time."""
    acting, admin = world
    from engine.approvals import Hold, decide, gate, record, set_rule

    mate = uuid.uuid4()
    admin.execute("insert into auth.users (id, email) values (%s,%s)",
                  (mate, "mate@race.test"))
    admin.execute(
        "insert into public.memberships (org_id, user_id, role,"
        " status, email) select id, %s, 'manager', 'active', %s"
        "  from public.organisations", (mate, "mate@race.test"))

    with acting() as c:
        set_rule(c, "adjust", 0)
        asked = {"sku": "RGT-1", "branch": "KHI", "counted": 50,
                 "note": "gone"}
        try:
            gate(c, "adjust", asked)
        except Hold as hold:
            held_payload = hold
    with acting() as c:
        held = record(c, held_payload)

    import contextlib
    import json as _json

    @contextlib.contextmanager
    def as_mate():
        c = psycopg.connect(DSN, autocommit=True)
        try:
            with c.transaction():
                c.execute("set local role authenticated")
                c.execute(
                    "select set_config('request.jwt.claims', %s, true)",
                    (_json.dumps({"sub": str(mate),
                                  "role": "authenticated"}),))
                yield c
        finally:
            c.close()

    def release(_i):
        with as_mate() as c:
            return decide(c, held, approve=True)

    out = race(release)
    assert len(won(out)) == 1, out
    moves = admin.execute(
        "select count(*) from public.stock_movement"
        " where reason = 'adjustment'").fetchone()[0]
    assert moves == 1, f"the write-off was carried out {moves} times"
    left = float(admin.execute("select sum(qty) from"
                               " public.stock_movement").fetchone()[0])
    assert left == 50.0


def test_two_stocktakes_cannot_be_open_on_one_branch(world):
    acting, admin = world
    from engine.operations import open_stocktake

    def start(_i):
        with acting() as c:
            return open_stocktake(c, "KHI")

    out = race(start)
    open_now = admin.execute(
        "select count(*) from public.stocktakes"
        " where status = 'open'").fetchone()[0]
    assert open_now == 1, f"{open_now} counts open on one branch"
    assert len(won(out)) >= 1, out


def test_the_database_refuses_an_over_allocation_too(world):
    """The lock in take_payment is what makes two simultaneous
    payments queue. This is what holds when something writes an
    allocation without taking it -- an import, a fix by hand, or
    the next version of the code."""
    acting, admin = world
    admin.execute(
        "insert into public.invoices (org_id, customer_id, location_id,"
        " invoice_no, invoice_date, due_date, amount, amount_paid)"
        " select o.id, c.id, l.id, 'INV-1', current_date - 40,"
        "        current_date - 10, 100000, 0"
        "  from public.organisations o, public.customers c,"
        "       public.locations l")
    with acting() as c:
        from engine.operations import take_payment

        take_payment(c, "SHIFA", 100000, reference="CHQ-1",
                     allocate=[{"invoice": "INV-1", "amount": 100000}])

    with pytest.raises(Exception) as caught:
        admin.execute(
            "insert into public.payment_allocations (org_id,"
            " payment_id, invoice_id, amount)"
            " select p.org_id, p.id, i.id, 50000"
            "   from public.payments p, public.invoices i limit 1")
    assert "hides the credit owed back" in str(caught.value)


def test_paying_the_rest_of_an_invoice_still_works(world):
    """The check is about going past the total, not about a second
    payment. Half now and half next month is ordinary."""
    acting, admin = world
    from engine.operations import take_payment

    admin.execute(
        "insert into public.invoices (org_id, customer_id, location_id,"
        " invoice_no, invoice_date, due_date, amount, amount_paid)"
        " select o.id, c.id, l.id, 'INV-1', current_date - 40,"
        "        current_date - 10, 100000, 0"
        "  from public.organisations o, public.customers c,"
        "       public.locations l")
    for part in (40000, 60000):
        with acting() as c:
            take_payment(c, "SHIFA", part, reference=f"CHQ-{part}",
                         allocate=[{"invoice": "INV-1",
                                    "amount": part}])
    got = float(admin.execute(
        "select sum(amount) from"
        " public.payment_allocations").fetchone()[0])
    assert got == 100000.0
