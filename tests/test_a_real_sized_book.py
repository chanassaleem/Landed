"""Every screen, against a book the size of a real one.

The seed this product is developed against has four items and a
handful of movements. That is the right size for seeing whether a
screen works and no use at all for seeing whether it is usable: a
query that is instant on forty rows and quadratic underneath looks
identical on the seed and times out on a customer.

What this found, on 179,200 movements and 3,285 invoices:

  /api/invoices       8.1s -> 0.57s
  /api/module/sell    7.9s -> 0.61s

Both for the same reason, and it is worth stating because it will
happen again. public.sold_not_invoiced carried a money figure per
row. Under row-level security the planner cannot flatten a view into
the join around it, so it re-ran the landed-cost aggregate once per
unbilled sale -- 180ms as the table owner, 9.8 seconds through the
policies, to show sixty rows. Then, having stopped pricing them, it
still had to check every sale in three years against invoice_lines
before it could take the newest sixty.

So: limit before you price, and bound a "what is outstanding"
question to a window. Neither is an index.

The budgets below are generous on purpose. They are there to catch
something going from half a second to eight, not to hold a number to
the millisecond on a machine whose speed nobody controls.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid

import pytest

psycopg = pytest.importorskip("psycopg")
from fastapi.testclient import TestClient

DSN = os.environ.get("LANDED_TEST_DSN")
pytestmark = [
    pytest.mark.skipif(not DSN, reason="LANDED_TEST_DSN not set"),
    pytest.mark.slow,
]

import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
WHO = uuid.UUID("11111111-1111-1111-1111-111111111111")

# What a screen may take before somebody notices. Generous: these
# catch a regression into seconds, not a drift of fifty milliseconds.
BUDGET_MS = 2500
# The two that carry a whole table to the browser get more room,
# and their size is reported rather than asserted.
HEAVY = {"/api/module/stock", "/api/module/sell", "/api/today"}
HEAVY_MS = 4000


@pytest.fixture(scope="module")
def big():
    """A three-year book, built once for the whole file."""
    from psycopg import conninfo

    parts = conninfo.conninfo_to_dict(DSN)
    admin = conninfo.make_conninfo(**{**parts, "dbname": "postgres"})
    name = "landed_sized"
    with psycopg.connect(admin, autocommit=True) as con:
        con.execute(f'drop database if exists "{name}" with (force)')
        con.execute(f'create database "{name}"')
    dsn = conninfo.make_conninfo(**{**parts, "dbname": name})

    with psycopg.connect(dsn, autocommit=True) as con:
        for path in [ROOT / "supabase" / "tests" / "00_supabase_shim.sql",
                     *sorted((ROOT / "supabase" / "migrations")
                             .glob("*.sql"))]:
            con.execute(path.read_text())
        con.execute("insert into auth.users (id, email)"
                    " values (%s, 'big@test')", (WHO,))
        con.execute("insert into public.organisations (name, created_by)"
                    " values ('Big Importer', %s)", (WHO,))

    # Smaller than the three-year book the numbers above came from,
    # so the suite stays runnable. Still two orders of magnitude
    # past the seed, which is where the shapes show up.
    out = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "big_book.py"),
         "--items", "150", "--days", "400", "--lines-a-day", "8",
         "--customers", "120"],
        cwd=ROOT, env={**os.environ, "DATABASE_URL": dsn},
        capture_output=True, text=True, timeout=600)
    assert out.returncode == 0, out.stdout + out.stderr
    yield dsn


@pytest.fixture(scope="module")
def client(big, request):
    import engine.db.supabase as sup
    import web.app as webapp
    from engine.supabase_auth import Claims
    from tests.test_people_api import RealDatabase
    from web import session

    keep = (webapp.verifier, webapp.auth, sup.database)

    webapp.verifier = lambda: type("V", (), {"verify": staticmethod(
        lambda t: Claims(user_id=str(WHO), email="big@test",
                         expires_at=int(time.time()) + 3600))})()
    sup.database = lambda: RealDatabase(big, "big@test")

    class FakeAuth(session.Auth):
        def __init__(self):
            super().__init__("https://x.supabase.co", "k")

        def sign_in(self, e, p):
            return session.Tokens("a", "r", 3600)

    webapp.auth = lambda: FakeAuth()

    def put_back():
        webapp.verifier, webapp.auth, sup.database = keep
    request.addfinalizer(put_back)

    c = TestClient(webapp.app)
    c.post("/auth/sign-in", json={"email": "big@test", "password": "x"})
    return c


def fastest(c, path, tries=3):
    best = None
    for _ in range(tries):
        t = time.time()
        r = c.get(path)
        took = (time.time() - t) * 1000
        best = took if best is None else min(best, took)
    return r, best


def test_the_book_is_actually_big(big):
    with psycopg.connect(big, autocommit=True) as con:
        n = con.execute("select count(*) from"
                        " public.stock_movement").fetchone()[0]
    assert n > 10_000, (
        f"only {n} movements -- a test that proves nothing about "
        f"size is worse than no test, because it reads as though it "
        f"does")


def test_every_screen_answers_inside_its_budget(client):
    """Walked rather than listed, so a module added later is covered
    by this without anybody remembering to add it."""
    mods = client.get("/api/modules").json()
    paths = ["/api/today", "/api/me", "/api/settings", "/api/users",
             "/api/invoices", "/api/what-happened", "/api/approvals",
             "/api/history", "/api/receiving", "/api/stocktake"]
    paths += [f"/api/module/{m['id']}" for m in mods.get("modules", [])]

    slow = []
    for p in paths:
        r, ms = fastest(client, p)
        assert r.status_code == 200, f"{p} answered {r.status_code}"
        cap = HEAVY_MS if p in HEAVY else BUDGET_MS
        if ms > cap:
            slow.append(f"{p} {ms:.0f}ms (budget {cap})")
    assert not slow, "slower than their budget:\n  " + "\n  ".join(slow)


def test_the_two_that_were_eight_seconds_are_not(client):
    """Named on their own, because a shared budget would let one of
    them crawl back up while the other stayed fast."""
    for p in ("/api/invoices", "/api/module/sell"):
        _r, ms = fastest(client, p)
        assert ms < 2500, f"{p} took {ms:.0f}ms; it was 8,000 once"


def test_unbilled_sales_are_bounded_by_a_window(big):
    """Not the whole ledger. Checking every sale in three years
    against invoice_lines before taking the newest sixty was 4.8
    seconds, and a three-year backlog of unbilled sales is a
    different problem from a forgotten delivery this week."""
    with psycopg.connect(big, autocommit=True) as con:
        src = con.execute(
            "select pg_get_viewdef('public.sold_not_invoiced', true)"
        ).fetchone()[0]
    assert "CURRENT_DATE" in src.upper(), src[-400:]
    assert "avg_unit_cost" not in src, (
        "the view prices every row again, which is the 9.8 seconds")


def test_a_screen_that_carries_a_whole_table_says_how_big(client):
    """Not a failure, a measurement. Stock and Sales hand the
    browser every row so the grid can search them without another
    round trip, and on a real book that is megabytes. Recorded here
    so a change that doubles it is visible rather than discovered on
    somebody's phone."""
    sizes = {}
    for p in ("/api/module/stock", "/api/module/sell",
              "/api/module/customers"):
        r = client.get(p)
        sizes[p] = len(r.content)
    assert all(v > 0 for v in sizes.values())
    for p, v in sizes.items():
        assert v < 12_000_000, f"{p} is {v:,} bytes"
