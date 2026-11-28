"""Opening a customer or a supplier.

The grid answers "who owes the most". This answers the question
somebody asks next, on the phone to that customer: what are these
invoices, when were they raised, what have they paid, and who moved
their credit limit the week before the order that went unpaid.

Suppliers were worse off: counted on a tile and listed nowhere, so
the only way to see one was to count it.

Driven in Chromium: Aga Lab opened with "Outstanding 6.4L / On
account -" and INV-1003 under it; Roche Diagnostics opened with
PO-4411 and SHP-77.
"""

from __future__ import annotations

import os
import pathlib
import uuid

import pytest

psycopg = pytest.importorskip("psycopg")
from fastapi.testclient import TestClient

import web.app as webapp
from web import session

DSN = os.environ.get("LANDED_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="LANDED_TEST_DSN not set")

ROOT = pathlib.Path(__file__).resolve().parent.parent


@pytest.fixture
def book(monkeypatch):
    import time
    from datetime import date, timedelta

    from engine.supabase_auth import Claims

    con = psycopg.connect(DSN, autocommit=True)
    for s in ("public", "app", "auth"):
        con.execute(f"drop schema if exists {s} cascade")
    con.execute("create schema public")
    shim = ROOT / "supabase" / "tests" / "00_supabase_shim.sql"
    for path in [shim,
                 *sorted((ROOT / "supabase" / "migrations").glob("*.sql"))]:
        con.execute(path.read_text())

    owner = uuid.uuid4()
    con.execute("insert into auth.users (id, email) values (%s,%s)",
                (owner, "detail@book.test"))

    monkeypatch.setattr(
        webapp, "verifier",
        lambda: type("V", (), {"verify": staticmethod(lambda t: Claims(
            user_id=str(owner), email="detail@book.test",
            expires_at=int(time.time()) + 3600))})())

    class FakeAuth(session.Auth):
        def __init__(self):
            super().__init__("https://example.supabase.co", "anon-key")

        def sign_in(self, email, password):
            return session.Tokens("access-token", "refresh-token", 3600)

    monkeypatch.setattr(webapp, "auth", lambda: FakeAuth())

    import engine.db.supabase as sup
    from tests.test_people_api import RealDatabase
    monkeypatch.setattr(sup, "database",
                        lambda: RealDatabase(DSN, "detail@book.test"))
    monkeypatch.setenv("LANDED_ENV", "dev")

    client = TestClient(webapp.app)
    assert client.post("/auth/sign-in",
                       json={"email": "detail@book.test",
                             "password": "x"}).status_code == 200
    assert client.post("/api/organisation",
                       json={"name": "Detail Co"}).status_code == 200

    def as_owner():
        return RealDatabase(DSN, "detail@book.test").as_user(owner)

    today = date.today()
    with as_owner() as c:
        c.execute("insert into public.locations (org_id, code, name)"
                  " select id, 'KHI', 'Karachi' from public.organisations")
        c.execute("insert into public.customers (org_id, code, name,"
                  " credit_limit) select id, 'SHIFA', 'Shifa', 500000"
                  "  from public.organisations")
        c.execute("insert into public.suppliers (org_id, code, name)"
                  " select id, 'ROCHE', 'Roche' from public.organisations")
        c.execute("insert into public.items (org_id, sku, description,"
                  " lead_time_days) select id, 'RGT-1', 'Reagent', 30"
                  "  from public.organisations")
        for no, days, amount in (("INV-1", 60, 400_000),
                                 ("INV-2", 10, 150_000)):
            c.execute(
                "insert into public.invoices (org_id, customer_id,"
                " location_id, invoice_no, invoice_date, due_date,"
                " amount, amount_paid)"
                " select o.id, cu.id, l.id, %s, %s, %s, %s, 0"
                "  from public.organisations o, public.customers cu,"
                "       public.locations l",
                (no, today - timedelta(days=days),
                 today - timedelta(days=days - 30), amount))
    assert client.post("/api/order", json={
        "po_number": "PO-1", "supplier": "ROCHE", "branch": "KHI",
        "currency": "PKR", "fx_rate": 1,
        "lines": [{"sku": "RGT-1", "qty": 100, "unit_price": 900}],
    }).status_code == 200
    assert client.post("/api/record/shipment", json={
        "reference": "SHP-1", "supplier_code": "ROCHE", "mode": "sea",
        "status": "in_transit"}).status_code == 200
    yield client, as_owner
    con.close()


def test_a_customer_opens_with_their_invoices(book):
    client, _ = book
    r = client.get("/api/detail/customer/SHIFA")
    assert r.status_code == 200, r.text[:300]
    d = r.json()
    assert d["name"] == "Shifa"
    assert {x["ref"] for x in d["documents"]} == {"INV-1", "INV-2"}
    assert d["outstanding"] == 550_000


def test_a_payment_shows_against_the_customer(book):
    client, _ = book
    assert client.post("/api/payment", json={
        "customer": "SHIFA", "amount": 400_000, "received_on": "2026-11-20",
        "reference": "CHQ-1",
        "allocate": [{"invoice": "INV-1", "amount": 400_000}]
    }).status_code == 200
    d = client.get("/api/detail/customer/SHIFA").json()
    assert d["outstanding"] == 150_000
    assert [p["reference"] for p in d["payments"]] == ["CHQ-1"]
    settled = [x for x in d["documents"] if x["ref"] == "INV-1"][0]
    assert settled["outstanding"] == 0


def test_money_on_account_is_shown(book):
    """Ringing somebody who is already in credit is how a good
    customer is lost."""
    client, _ = book
    assert client.post("/api/payment", json={
        "customer": "SHIFA", "amount": 50_000,
        "received_on": "2026-11-20"}).status_code == 200
    assert client.get("/api/detail/customer/SHIFA").json()["on_account"] \
        == 50_000


def test_a_supplier_opens_with_their_orders_and_shipments(book):
    client, _ = book
    r = client.get("/api/detail/supplier/ROCHE")
    assert r.status_code == 200, r.text[:300]
    d = r.json()
    assert d["name"] == "Roche"
    assert [x["ref"] for x in d["documents"]] == ["PO-1"]
    assert d["documents"][0]["outstanding"] == 90_000
    assert [s["reference"] for s in d["shipments"]] == ["SHP-1"]


def test_what_somebody_typed_over_comes_with_it(book):
    """A credit limit raised the week before the order that went
    unpaid is the half of the story the documents never carry."""
    client, as_owner = book
    with as_owner() as c:
        c.execute("update public.customers set credit_limit = 900000"
                  " where code = 'SHIFA'")
    d = client.get("/api/detail/customer/SHIFA").json()
    moved = [h for h in d["history"] if h["field"] == "credit_limit"]
    assert moved, d["history"]
    assert moved[0]["became"] == "900000.00"


def test_an_unknown_record_is_named(book):
    client, _ = book
    r = client.get("/api/detail/customer/NOBODY")
    assert r.status_code == 404
    assert "NOBODY" in r.json()["error"]


def test_a_kind_that_is_not_a_record_is_refused(book):
    client, _ = book
    assert client.get("/api/detail/goat/SHIFA").status_code == 404


PLATFORM = (ROOT / "web" / "static" / "platform.js").read_text()


def test_a_customer_row_opens():
    i = PLATFORM.index("    customers: {")
    spec = PLATFORM[i:PLATFORM.index("\n    equipment: {", i)]
    assert "opens: 'customer'" in spec


def test_suppliers_are_listed_rather_than_only_counted():
    i = PLATFORM.index("    customers: {")
    spec = PLATFORM[i:PLATFORM.index("\n    equipment: {", i)]
    assert "key: 'suppliers'" in spec
    assert "opens: 'supplier'" in spec


def test_a_plain_list_is_not_described_as_things_to_deal_with():
    """"3 to deal with" over the people you buy from reads as three
    problems."""
    i = PLATFORM.index("const plain = pan.kind === 'list'")
    assert "to deal with" in PLATFORM[i:i + 400]
    i2 = PLATFORM.index("        key: 'suppliers',")
    assert "kind: 'list'" in PLATFORM[i2:i2 + 120]
