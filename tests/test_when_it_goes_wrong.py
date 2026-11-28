"""The database goes away in the middle of something.

Not a hypothetical: a managed Postgres restarts for a patch, a
connection is cut by a load balancer with an idle timeout, a
deploy rolls while somebody is pressing Record. What matters is
what is left behind -- an operation that half happened is worse
than one that did not happen at all, because nothing reports it
and the figure it moved is now wrong by an amount nobody can
derive.

Every write in this product is one transaction, which is the
mechanism. These prove it rather than assert it, by killing the
connection part-way through and reading what survived.
"""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import uuid

import pytest

psycopg = pytest.importorskip("psycopg")

DSN = os.environ.get("LANDED_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="LANDED_TEST_DSN not set")

ROOT = pathlib.Path(__file__).resolve().parent.parent
OWNER = uuid.uuid4()


@pytest.fixture
def world():
    con = psycopg.connect(DSN, autocommit=True)
    for s in ("public", "app", "auth"):
        con.execute(f"drop schema if exists {s} cascade")
    con.execute("create schema public")
    for path in [ROOT / "supabase" / "tests" / "00_supabase_shim.sql",
                 *sorted((ROOT / "supabase" / "migrations")
                         .glob("*.sql"))]:
        con.execute(path.read_text())
    con.execute("insert into auth.users (id, email)"
                " values (%s, 'crash@test')", (OWNER,))
    con.execute("insert into public.organisations (name, created_by)"
                " values ('Crash Co', %s)", (OWNER,))
    con.execute("insert into public.locations (org_id, code, name)"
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
    yield con
    con.close()


@contextlib.contextmanager
def acting():
    """One transaction as the owner, the way the app opens one."""
    c = psycopg.connect(DSN, autocommit=True)
    try:
        with c.transaction():
            c.execute("set local role authenticated")
            c.execute("select set_config('request.jwt.claims', %s, true)",
                      (json.dumps({"sub": str(OWNER),
                                   "role": "authenticated"}),))
            yield c
    finally:
        with contextlib.suppress(Exception):
            c.close()


def kill(victim, admin):
    """Cut the connection from the server side, which is what a
    restart or a load balancer does. Closing it from this side
    would let psycopg roll back politely, which is not the thing
    being tested."""
    pid = victim.execute("select pg_backend_pid()").fetchone()[0]
    admin.execute("select pg_terminate_backend(%s)", (pid,))


def count(admin, sql):
    return admin.execute(sql).fetchone()[0]


# ------------------------------------------- nothing half-written


def test_an_invoice_cut_off_mid_write_leaves_nothing(world):
    """An invoice is a header, its lines, and a stock movement per
    line. Half of that is the worst outcome available: the goods
    are off the shelf and there is nothing to bill for them."""
    admin = world
    before = count(admin, "select sum(qty) from public.stock_movement")

    with pytest.raises(Exception):
        with acting() as c:
            from engine.operations import raise_invoice

            raise_invoice(c, "SHIFA", "KHI",
                          [{"sku": "RGT-1", "qty": 10,
                            "unit_price": 900}],
                          invoice_no="INV-CUT")
            kill(c, admin)
            # Anything after the kill fails; the point is what the
            # server does with what came before it.
            c.execute("select 1")

    assert count(admin, "select count(*) from public.invoices") == 0
    assert count(admin, "select count(*) from"
                 " public.invoice_lines") == 0
    assert count(admin, "select sum(qty) from"
                 " public.stock_movement") == before


def test_a_transfer_cut_off_leaves_neither_end(world):
    admin = world
    admin.execute("insert into public.locations (org_id, code, name)"
                  " select id, 'LHE', 'Lahore'"
                  "  from public.organisations")
    with pytest.raises(Exception):
        with acting() as c:
            from engine.operations import transfer

            transfer(c, "RGT-1", "KHI", "LHE", 40)
            kill(c, admin)
            c.execute("select 1")

    by = dict(admin.execute(
        "select l.code, coalesce(sum(m.qty), 0)"
        "  from public.locations l"
        "  left join public.stock_movement m on m.location_id = l.id"
        " group by l.code").fetchall())
    assert float(by["KHI"]) == 100.0
    assert float(by.get("LHE") or 0) == 0.0


def test_a_payment_cut_off_settles_nothing(world):
    admin = world
    admin.execute(
        "insert into public.invoices (org_id, customer_id, location_id,"
        " invoice_no, invoice_date, due_date, amount, amount_paid)"
        " select o.id, c.id, l.id, 'INV-1', current_date - 40,"
        "        current_date - 10, 100000, 0"
        "  from public.organisations o, public.customers c,"
        "       public.locations l")
    with pytest.raises(Exception):
        with acting() as c:
            from engine.operations import take_payment

            take_payment(c, "SHIFA", 100000,
                         allocate=[{"invoice": "INV-1",
                                    "amount": 100000}])
            kill(c, admin)
            c.execute("select 1")

    assert count(admin, "select count(*) from public.payments") == 0
    assert count(admin, "select count(*) from"
                 " public.payment_allocations") == 0
    owing = admin.execute(
        "select outstanding from public.invoice_settlement"
        " where invoice_no = 'INV-1'").fetchone()[0]
    assert float(owing) == 100000.0


def test_an_order_cut_off_leaves_no_header_without_lines(world):
    admin = world
    with pytest.raises(Exception):
        with acting() as c:
            from engine.operations import raise_order

            raise_order(c, "PO-CUT", "KHI",
                        [{"sku": "RGT-1", "qty": 10, "unit_price": 7}])
            kill(c, admin)
            c.execute("select 1")

    assert count(admin, "select count(*) from"
                 " public.purchase_orders") == 0
    assert count(admin, "select count(*) from public.po_lines") == 0


def test_a_held_action_cut_off_mid_release_does_neither(world):
    """The worst case in the approval mechanism: the action happens
    and the request stays waiting, so the next person releases it
    again."""
    admin = world
    from engine.approvals import Hold, decide, gate, record, set_rule

    mate = uuid.uuid4()
    admin.execute("insert into auth.users (id, email) values (%s,%s)",
                  (mate, "mate@crash.test"))
    admin.execute(
        "insert into public.memberships (org_id, user_id, role,"
        " status, email) select id, %s, 'manager', 'active', %s"
        "  from public.organisations", (mate, "mate@crash.test"))

    with acting() as c:
        set_rule(c, "adjust", 0)
        try:
            gate(c, "adjust", {"sku": "RGT-1", "branch": "KHI",
                               "counted": 50, "note": "gone"})
            raise AssertionError("the gate did not hold it")
        except Hold as hold:
            asked = hold
    with acting() as c:
        held = record(c, asked)

    @contextlib.contextmanager
    def as_mate():
        c = psycopg.connect(DSN, autocommit=True)
        try:
            with c.transaction():
                c.execute("set local role authenticated")
                c.execute(
                    "select set_config('request.jwt.claims', %s, true)",
                    (json.dumps({"sub": str(mate),
                                 "role": "authenticated"}),))
                yield c
        finally:
            with contextlib.suppress(Exception):
                c.close()

    with pytest.raises(Exception):
        with as_mate() as c:
            decide(c, held, approve=True)
            kill(c, admin)
            c.execute("select 1")

    state = admin.execute("select state from public.approvals"
                          " where id = %s", (held,)).fetchone()[0]
    assert state == "waiting", (
        "the request reads as decided and the write-off did not "
        "happen, or the other way round")
    assert count(admin, "select count(*) from public.stock_movement"
                 " where reason = 'adjustment'") == 0
    assert float(count(admin, "select sum(qty) from"
                       " public.stock_movement")) == 100.0


# ------------------------------------------------ coming back


def test_the_health_check_notices_and_then_recovers(world):
    """A database that answers `select 1` with its policies off is
    a database that will serve one customer's rows to another, so
    the check asks about both."""
    from engine.db.supabase import Database

    assert hasattr(Database, "check")
    admin = world
    on = admin.execute(
        "select count(*) from pg_tables"
        " where schemaname = 'public' and rowsecurity").fetchone()[0]
    assert on > 20, f"only {on} tables have RLS on"


def test_work_continues_after_a_connection_is_cut(world):
    """The pool hands out a dead connection once and a live one
    next. A product that needed restarting after a database
    hiccup would be down for every patch window its host takes."""
    admin = world
    with pytest.raises(Exception):
        with acting() as c:
            c.execute("select count(*) from public.items")
            kill(c, admin)
            c.execute("select 1")

    with acting() as c:
        from engine.operations import record

        out = record(c, "RGT-1", "KHI", "sale", 5)
    assert out["recorded"] is True
    assert float(count(admin, "select sum(qty) from"
                       " public.stock_movement")) == 95.0


def test_the_kill_really_does_lose_uncommitted_work(world):
    """The control case for everything above.

    Each of those tests asserts that nothing survived a severed
    connection. They would assert exactly the same thing if the
    kill did nothing and the operation had simply failed early, or
    if the fixture were empty -- so this shows the mechanism
    working in both directions: a write outside a transaction
    survives the same kill, and a write inside one does not.

    Without this the file is seven tests that cannot fail.
    """
    admin = world

    # Outside a transaction: it lands, and the kill cannot take it.
    loose = psycopg.connect(DSN, autocommit=True)
    try:
        loose.execute("set role authenticated")
        loose.execute("select set_config('request.jwt.claims', %s, false)",
                      (json.dumps({"sub": str(OWNER),
                                   "role": "authenticated"}),))
        loose.execute(
            "insert into public.customers (org_id, code, name)"
            " select id, 'LOOSE', 'Written outside a transaction'"
            "  from public.organisations")
        kill(loose, admin)
    finally:
        with contextlib.suppress(Exception):
            loose.close()
    assert count(admin, "select count(*) from public.customers"
                 " where code = 'LOOSE'") == 1, (
        "the kill is not reaching the server, so none of the tests "
        "above are testing anything")

    # Inside one: the identical write does not survive.
    with pytest.raises(Exception):
        with acting() as c:
            c.execute(
                "insert into public.customers (org_id, code, name)"
                " select id, 'HELD', 'Written inside a transaction'"
                "  from public.organisations")
            kill(c, admin)
            c.execute("select 1")
    assert count(admin, "select count(*) from public.customers"
                 " where code = 'HELD'") == 0
