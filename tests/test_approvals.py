"""Some things take two people.

Everything in this product has been one person pressing a button,
which is right for almost all of it. But a few actions share a
shape: one person can do them alone, each is plausible on its own,
and the loss only shows up in aggregate months later. Writing stock
off. Raising a credit limit. Recording money that nobody paid.

Maker-checker properly, which means the action is held rather than
done and then reviewed. Review after the fact is a much weaker
thing, because by then the money has gone.

The rule that makes it worth anything is that the checker is not
the maker, and it is tested here against the database rather than
against the application -- the whole point of a control is that it
holds when the code above it is wrong.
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

OWNER = uuid.uuid4()
MATE = uuid.uuid4()


@pytest.fixture
def two(monkeypatch):
    """An owner and a manager, either of whom can be signed in."""
    import time

    from engine.supabase_auth import Claims

    con = psycopg.connect(DSN, autocommit=True)
    for s in ("public", "app", "auth"):
        con.execute(f"drop schema if exists {s} cascade")
    con.execute("create schema public")
    shim = ROOT / "supabase" / "tests" / "00_supabase_shim.sql"
    for path in [shim,
                 *sorted((ROOT / "supabase" / "migrations").glob("*.sql"))]:
        con.execute(path.read_text())

    for who, email in ((OWNER, "owner@two.test"), (MATE, "mate@two.test")):
        con.execute("insert into auth.users (id, email) values (%s,%s)",
                    (who, email))

    # Who the app thinks is signed in. Flipped by the tests.
    signed = {"id": OWNER, "email": "owner@two.test"}

    monkeypatch.setattr(
        webapp, "verifier",
        lambda: type("V", (), {"verify": staticmethod(lambda t: Claims(
            user_id=str(signed["id"]), email=signed["email"],
            expires_at=int(time.time()) + 3600))})())

    class FakeAuth(session.Auth):
        def __init__(self):
            super().__init__("https://example.supabase.co", "anon-key")

        def sign_in(self, email, password):
            return session.Tokens("access-token", "refresh-token", 3600)

    monkeypatch.setattr(webapp, "auth", lambda: FakeAuth())

    import engine.db.supabase as sup
    from tests.test_people_api import RealDatabase
    monkeypatch.setattr(
        sup, "database", lambda: RealDatabase(DSN, signed["email"]))
    monkeypatch.setenv("LANDED_ENV", "dev")

    client = TestClient(webapp.app)
    assert client.post("/auth/sign-in",
                       json={"email": "owner@two.test",
                             "password": "x"}).status_code == 200
    assert client.post("/api/organisation",
                       json={"name": "Two People Co"}).status_code == 200

    def as_owner():
        return RealDatabase(DSN, "owner@two.test").as_user(OWNER)

    with as_owner() as c:
        org = c.execute("select id from public.organisations").fetchone()[0]
        c.execute(
            "insert into public.memberships (org_id, user_id, role,"
            " status, email) values (%s,%s,'manager','active',%s)",
            (org, MATE, "mate@two.test"))
        c.execute("insert into public.locations (org_id, code, name)"
                  " select id, 'KHI', 'Karachi' from public.organisations")
        c.execute("insert into public.customers (org_id, code, name,"
                  " credit_limit) select id, 'SHIFA', 'Shifa', 200000"
                  "  from public.organisations")
        c.execute("insert into public.items (org_id, sku, description,"
                  " lead_time_days) select id, 'RGT-1', 'Reagent', 30"
                  "  from public.organisations")
        c.execute(
            "insert into public.stock_movement (org_id, item_id,"
            " location_id, qty, unit_cost, reason, occurred_at)"
            " select o.id, i.id, l.id, 100, 500, 'opening', current_date"
            "  from public.organisations o, public.items i,"
            "       public.locations l")
        c.execute(
            "insert into public.invoices (org_id, customer_id,"
            " location_id, invoice_no, invoice_date, due_date, amount,"
            " amount_paid) select o.id, cu.id, l.id, 'INV-1',"
            " current_date - 40, current_date - 10, 300000, 0"
            "  from public.organisations o, public.customers cu,"
            "       public.locations l")

    def be(who):
        signed["id"] = OWNER if who == "owner" else MATE
        signed["email"] = f"{who}@two.test"
        assert client.post("/auth/sign-in",
                           json={"email": signed["email"],
                                 "password": "x"}).status_code == 200

    yield client, as_owner, be
    con.close()


def rows(as_owner, sql, args=()):
    with as_owner() as c:
        return c.execute(sql, args).fetchall()


def said(r):
    d = r.json()
    return (d.get("error") or " ".join(d.get("problems") or [])).lower()


def waiting(client):
    return client.get("/api/approvals").json()["rows"]


def rule(client, kind, over):
    r = client.post("/api/approval-rule",
                    json={"kind": kind, "over_amount": over})
    assert r.status_code == 200, r.text[:300]


# ------------------------------------------------- holding an action


def test_a_write_off_under_the_threshold_just_happens(two):
    client, as_owner, _be = two
    rule(client, "adjust", 10_000)
    r = client.post("/api/adjust", json={
        "sku": "RGT-1", "branch": "KHI", "counted": 99,
        "note": "one broken"})
    assert r.status_code == 200, r.text[:300]
    assert r.json().get("waiting") is not True
    assert float(rows(as_owner, "select sum(qty) from"
                      " public.stock_movement")[0][0]) == 99.0


def test_a_write_off_over_it_waits(two):
    """500 a unit, fifty units gone: 25,000 of stock, and nothing on
    the shelf has changed until somebody else agrees."""
    client, as_owner, _be = two
    rule(client, "adjust", 10_000)
    r = client.post("/api/adjust", json={
        "sku": "RGT-1", "branch": "KHI", "counted": 50,
        "note": "cannot find them"})
    assert r.status_code == 200, r.text[:400]
    assert r.json()["waiting"] is True
    assert float(rows(as_owner, "select sum(qty) from"
                      " public.stock_movement")[0][0]) == 100.0

    held = waiting(client)
    assert len(held) == 1
    assert held[0]["kind"] == "adjust"
    assert held[0]["state"] == "waiting"
    assert "RGT-1" in held[0]["summary"]


def test_a_count_that_adds_stock_does_not_wait(two):
    """The control is about stock leaving. Finding more than the
    ledger says is worth recording and is nobody's route to a
    loss."""
    client, _as_owner, _be = two
    rule(client, "adjust", 10_000)
    r = client.post("/api/adjust", json={
        "sku": "RGT-1", "branch": "KHI", "counted": 140, "note": "found"})
    assert r.status_code == 200, r.text[:300]
    assert r.json().get("waiting") is not True


def test_raising_a_credit_limit_waits(two):
    """The order that was never going to be paid for starts with
    somebody quietly raising the ceiling."""
    client, as_owner, _be = two
    rule(client, "credit_limit", 100_000)
    r = client.patch("/api/record/customer/SHIFA",
                     json={"credit_limit": 900_000})
    assert r.status_code == 200, r.text[:300]
    assert r.json()["waiting"] is True
    assert float(rows(as_owner, "select credit_limit from"
                      " public.customers where code = 'SHIFA'")[0][0]) \
        == 200000.00
    held = waiting(client)[0]
    assert "Shifa" in held["summary"]
    assert "900,000" in held["summary"]
    assert "--" not in held["summary"], (
        "an ASCII double hyphen reads as a typo on screen")
    assert held["summary"].endswith(".")


def test_lowering_one_does_not_wait(two):
    """Lowering a limit is prudence. Holding it up for a day means
    somebody keeps shipping to a customer already judged a risk."""
    client, _a, _be = two
    rule(client, "credit_limit", 0)
    r = client.patch("/api/record/customer/SHIFA",
                     json={"credit_limit": 50_000})
    assert r.status_code == 200, r.text[:300]
    assert r.json().get("waiting") is not True


def test_a_released_limit_is_the_one_that_was_asked_for(two):
    client, as_owner, be = two
    rule(client, "credit_limit", 100_000)
    client.patch("/api/record/customer/SHIFA",
                 json={"name": "Shifa Trust", "credit_limit": 900_000})
    held = waiting(client)[0]
    be("mate")
    r = client.post(f"/api/approval/{held['id']}/approve", json={})
    assert r.status_code == 200, r.text[:300]
    got = rows(as_owner, "select credit_limit, name from"
               " public.customers where code = 'SHIFA'")[0]
    assert float(got[0]) == 900000.00
    assert got[1] == "Shifa Trust", (
        "the rest of the correction did not come with it")


def test_a_payment_over_the_threshold_waits(two):
    client, as_owner, _be = two
    rule(client, "payment", 250_000)
    r = client.post("/api/payment", json={
        "customer": "SHIFA", "amount": 300_000, "method": "cheque"})
    assert r.status_code == 200, r.text[:400]
    assert r.json()["waiting"] is True
    assert rows(as_owner, "select count(*) from public.payments")[0][0] == 0
    assert "300,000" in waiting(client)[0]["summary"]


def test_a_released_payment_lands(two):
    client, as_owner, be = two
    rule(client, "payment", 250_000)
    client.post("/api/payment", json={
        "customer": "SHIFA", "amount": 300_000, "method": "cheque"})
    held = waiting(client)[0]
    be("mate")
    assert client.post(f"/api/approval/{held['id']}/approve",
                       json={}).status_code == 200
    got = rows(as_owner, "select amount, method from public.payments")
    assert len(got) == 1
    assert float(got[0][0]) == 300000.00
    assert got[0][1] == "cheque"


def test_each_kind_has_its_own_threshold(two):
    """A business that wants every write-off seen and only large
    payments seen should not have to choose one number."""
    client, _a, _be = two
    rule(client, "adjust", 0)
    rule(client, "payment", 1_000_000)
    assert client.post("/api/adjust", json={
        "sku": "RGT-1", "branch": "KHI", "counted": 99,
        "note": "one"}).json()["waiting"] is True
    assert client.post("/api/payment", json={
        "customer": "SHIFA", "amount": 50_000}).json().get("waiting") \
        is not True


# ------------------------------------------------ releasing one


def test_a_second_person_releases_it_and_it_happens(two):
    client, as_owner, be = two
    rule(client, "adjust", 10_000)
    assert client.post("/api/adjust", json={
        "sku": "RGT-1", "branch": "KHI", "counted": 50,
        "note": "cannot find them"}).json()["waiting"] is True
    held = waiting(client)[0]

    be("mate")
    r = client.post(f"/api/approval/{held['id']}/approve", json={})
    assert r.status_code == 200, r.text[:400]
    assert float(rows(as_owner, "select sum(qty) from"
                      " public.stock_movement")[0][0]) == 50.0
    after = [a for a in waiting(client) if a["id"] == held["id"]][0]
    assert after["state"] == "approved"
    assert after["decided_by_email"] == "mate@two.test"


def test_the_maker_cannot_release_their_own(two):
    client, as_owner, _be = two
    rule(client, "adjust", 10_000)
    client.post("/api/adjust", json={
        "sku": "RGT-1", "branch": "KHI", "counted": 50, "note": "gone"})
    held = waiting(client)[0]
    r = client.post(f"/api/approval/{held['id']}/approve", json={})
    assert r.status_code in (400, 403)
    assert "own" in said(r) or "another" in said(r)
    assert float(rows(as_owner, "select sum(qty) from"
                      " public.stock_movement")[0][0]) == 100.0


def test_the_database_refuses_it_too(two):
    """The application check is a kindness. This is the control: it
    holds when the code above it is wrong."""
    client, as_owner, _be = two
    rule(client, "adjust", 10_000)
    client.post("/api/adjust", json={
        "sku": "RGT-1", "branch": "KHI", "counted": 50, "note": "gone"})
    held = waiting(client)[0]
    with pytest.raises(Exception) as caught:
        with as_owner() as c:
            c.execute(
                "update public.approvals set state = 'approved',"
                " decided_by = requested_by, decided_at = now()"
                " where id = %s", (held["id"],))
    assert "approvals_two_people" in str(caught.value)


def test_declining_it_leaves_the_world_alone(two):
    client, as_owner, be = two
    rule(client, "adjust", 10_000)
    client.post("/api/adjust", json={
        "sku": "RGT-1", "branch": "KHI", "counted": 50, "note": "gone"})
    held = waiting(client)[0]
    be("mate")
    r = client.post(f"/api/approval/{held['id']}/decline",
                    json={"why": "Recount it first."})
    assert r.status_code == 200, r.text[:300]
    assert float(rows(as_owner, "select sum(qty) from"
                      " public.stock_movement")[0][0]) == 100.0
    after = [a for a in waiting(client) if a["id"] == held["id"]][0]
    assert after["state"] == "declined"
    assert after["why"] == "Recount it first."


def test_declining_needs_a_reason(two):
    """A refusal with no reason is one the maker raises again
    unchanged."""
    client, _a, be = two
    rule(client, "adjust", 10_000)
    client.post("/api/adjust", json={
        "sku": "RGT-1", "branch": "KHI", "counted": 50, "note": "gone"})
    held = waiting(client)[0]
    be("mate")
    r = client.post(f"/api/approval/{held['id']}/decline", json={})
    assert r.status_code == 400
    assert "why" in said(r)


def test_a_maker_can_withdraw_their_own(two):
    client, _a, _be = two
    rule(client, "adjust", 10_000)
    client.post("/api/adjust", json={
        "sku": "RGT-1", "branch": "KHI", "counted": 50, "note": "gone"})
    held = waiting(client)[0]
    r = client.post(f"/api/approval/{held['id']}/withdraw", json={})
    assert r.status_code == 200, r.text[:300]
    after = [a for a in waiting(client) if a["id"] == held["id"]][0]
    assert after["state"] == "withdrawn"


def test_one_cannot_be_decided_twice(two):
    client, _a, be = two
    rule(client, "adjust", 10_000)
    client.post("/api/adjust", json={
        "sku": "RGT-1", "branch": "KHI", "counted": 50, "note": "gone"})
    held = waiting(client)[0]
    be("mate")
    assert client.post(f"/api/approval/{held['id']}/approve",
                       json={}).status_code == 200
    again = client.post(f"/api/approval/{held['id']}/approve", json={})
    assert again.status_code == 400
    assert "already" in said(again)


def test_what_is_released_is_what_was_asked_for(two):
    """Replayed from the payload rather than re-entered, so a
    checker cannot approve one thing and have another happen."""
    client, as_owner, be = two
    rule(client, "adjust", 10_000)
    client.post("/api/adjust", json={
        "sku": "RGT-1", "branch": "KHI", "counted": 37,
        "note": "counted twice"})
    held = waiting(client)[0]
    be("mate")
    client.post(f"/api/approval/{held['id']}/approve", json={})
    assert float(rows(as_owner, "select sum(qty) from"
                      " public.stock_movement")[0][0]) == 37.0
    note = rows(as_owner, "select note from public.stock_movement"
                " where reason = 'adjustment'")[0][0]
    assert "counted twice" in (note or "")


def test_a_release_that_fails_says_so_rather_than_reading_as_done(two):
    """The world moved between asking and releasing. An approval
    that cannot be carried out is not an approval that worked."""
    client, as_owner, be = two
    rule(client, "adjust", 10_000)
    client.post("/api/adjust", json={
        "sku": "RGT-1", "branch": "KHI", "counted": 50, "note": "gone"})
    held = waiting(client)[0]
    # The item is renamed underneath it.
    with as_owner() as c:
        c.execute("update public.items set sku = 'RGT-X'"
                  " where sku = 'RGT-1'")
    be("mate")
    r = client.post(f"/api/approval/{held['id']}/approve", json={})
    assert r.status_code == 400
    after = [a for a in waiting(client) if a["id"] == held["id"]][0]
    assert after["state"] == "waiting", (
        "a failed release marked the request as approved")
    assert after["outcome"]


# ------------------------------------------------------ the rules


def test_with_no_rule_nothing_waits(two):
    client, _a, _be = two
    r = client.post("/api/adjust", json={
        "sku": "RGT-1", "branch": "KHI", "counted": 1, "note": "all gone"})
    assert r.status_code == 200, r.text[:300]
    assert r.json().get("waiting") is not True


def test_a_threshold_of_zero_holds_everything(two):
    client, _a, _be = two
    rule(client, "adjust", 0)
    r = client.post("/api/adjust", json={
        "sku": "RGT-1", "branch": "KHI", "counted": 99, "note": "one"})
    assert r.json()["waiting"] is True


def test_a_rule_can_be_switched_off_without_losing_the_number(two):
    client, _a, _be = two
    rule(client, "adjust", 10_000)
    r = client.post("/api/approval-rule",
                    json={"kind": "adjust", "over_amount": None})
    assert r.status_code == 200, r.text[:300]
    out = client.post("/api/adjust", json={
        "sku": "RGT-1", "branch": "KHI", "counted": 10, "note": "gone"})
    assert out.json().get("waiting") is not True


def test_a_rule_for_something_that_cannot_be_replayed_is_refused(two):
    """A rule naming an unknown kind would hold actions that can
    never be released."""
    client, _a, _be = two
    r = client.post("/api/approval-rule",
                    json={"kind": "teleport", "over_amount": 1})
    assert r.status_code == 400
    assert "teleport" in said(r)


def test_only_an_owner_sets_the_rules(two):
    client, _a, be = two
    be("mate")
    r = client.post("/api/approval-rule",
                    json={"kind": "adjust", "over_amount": 5})
    assert r.status_code in (400, 403)


def test_everybody_can_see_what_is_waiting(two):
    """A queue only its approvers can read is one where the person
    who raised the request cannot tell whether it is still waiting,
    so they raise it again."""
    client, _a, be = two
    rule(client, "adjust", 10_000)
    client.post("/api/adjust", json={
        "sku": "RGT-1", "branch": "KHI", "counted": 50, "note": "gone"})
    be("mate")
    assert len(waiting(client)) == 1
    assert waiting(client)[0]["yours_to_decide"] is True


def test_the_maker_is_told_it_is_not_theirs_to_decide(two):
    client, _a, _be = two
    rule(client, "adjust", 10_000)
    client.post("/api/adjust", json={
        "sku": "RGT-1", "branch": "KHI", "counted": 50, "note": "gone"})
    assert waiting(client)[0]["yours_to_decide"] is False
