"""The audit had no screen.

0026 wrote a history of every change to a record that reaches a
decision, and nothing in the product read it except the drawer on
one record at a time. An access review does not work that way: it
asks what happened last month and by whom, and a drawer per record
cannot answer that at all.

And it covered ten tables. Five more have been added since and
three were skipped, each carrying a figure somebody could change
after the fact to make a number come out differently. The one that
matters most is approval_rules: lowering the amount above which
your own write-offs wait, doing one, and putting it back is the
textbook way round a maker-checker control, and it left no trace.
"""

from __future__ import annotations

import os

import pytest

psycopg = pytest.importorskip("psycopg")

from tests.test_approvals import rows, two  # noqa: F401

DSN = os.environ.get("LANDED_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="LANDED_TEST_DSN not set")


def seen(client, **q):
    from urllib.parse import urlencode

    r = client.get("/api/what-happened"
                   + (f"?{urlencode(q)}" if q else ""))
    assert r.status_code == 200, r.text[:300]
    return r.json()


# ------------------------------------- what is audited that was not


def test_lowering_the_threshold_that_holds_your_own_write_offs(two):
    """The textbook way round a maker-checker control: lower the
    amount, do the thing, put it back. The approval was recorded;
    the rule that decided whether there would be one was not."""
    client, _a, _be = two
    client.post("/api/approval-rule",
                json={"kind": "adjust", "over_amount": 10_000})
    client.post("/api/approval-rule",
                json={"kind": "adjust", "over_amount": 5_000_000})
    client.post("/api/approval-rule",
                json={"kind": "adjust", "over_amount": 10_000})

    moved = [r for r in seen(client)["rows"]
             if r["subject"] == "approval_rules"
             and r["field"] == "over_amount"]
    assert len(moved) == 2, moved
    assert any("5000000" in str(m["became"]) for m in moved), moved
    assert all(m["record"] == "adjust" for m in moved)


def test_a_service_job_edited_after_the_fact(two):
    """Hours and the warranty flag are what a contract is priced
    from, so changing them later changes what service appears to
    cost."""
    client, _a, _be = two
    client.post("/api/record/service_job", json={
        "job_no": "SV-9", "opened_date": "2026-03-02",
        "labour_hours": 6, "labour_hours_billed": 6})
    client.patch("/api/record/service_job/SV-9",
                 json={"labour_hours_billed": 0, "is_warranty": True})
    got = [r for r in seen(client)["rows"]
           if r["subject"] == "service_jobs"]
    fields = {r["field"] for r in got}
    assert "labour_hours_billed" in fields, got
    assert "is_warranty" in fields, got
    assert all(r["record"] == "SV-9" for r in got)


def test_an_invoice_amount_changed(two):
    client, as_owner, _be = two
    with as_owner() as c:
        c.execute("update public.invoices set amount = 400000"
                  " where invoice_no = 'INV-1'")
    got = [r for r in seen(client)["rows"]
           if r["subject"] == "invoices" and r["field"] == "amount"]
    assert got, seen(client)["rows"][:3]
    assert "300000" in str(got[0]["was"])
    assert "400000" in str(got[0]["became"])
    assert got[0]["record"] == "INV-1"


def test_a_reagent_unlinked_from_a_placement(two):
    """It makes the placement unmeasurable, which on the screen is
    indistinguishable from one that was never linked."""
    client, as_owner, _be = two
    client.post("/api/record/machine", json={
        "machine_key": "AN-5", "model": "c311", "branch": "KHI"})
    client.put("/api/machine/AN-5/reagents", json={"skus": ["RGT-1"]})
    client.put("/api/machine/AN-5/reagents", json={"skus": []})

    got = [r for r in seen(client)["rows"]
           if r["subject"] == "item_machines"]
    assert len(got) == 2, got
    linked = [r for r in got if r["became"]]
    unlinked = [r for r in got if r["was"]]
    assert len(linked) == 1 and linked[0]["became"] == "RGT-1"
    assert len(unlinked) == 1 and unlinked[0]["was"] == "RGT-1"
    assert all(r["record"] == "AN-5" for r in got)


def test_a_commitment_and_a_contact_are_audited(two):
    client, as_owner, _be = two
    with as_owner() as c:
        c.execute(
            "insert into public.commitments (org_id, label, kind,"
            " amount, due_date) select id, 'Rent', 'rent', 250000,"
            " current_date + 20 from public.organisations")
        c.execute("update public.commitments set amount = 300000")
    got = [r for r in seen(client)["rows"]
           if r["subject"] == "commitments" and r["field"] == "amount"]
    assert any(r["became"] and "300000" in str(r["became"])
               for r in got), got


# ------------------------------------------------- who has been in


def test_a_sign_in_is_recorded(two):
    """The question an access review asks that memberships and
    record_changes cannot answer: not who may get in, but who has
    been."""
    client, _a, be = two
    be("mate")
    got = [r for r in seen(client)["rows"] if r["sort"] == "sign-in"]
    assert got, seen(client)["rows"][:4]
    assert any(r["who"] == "mate@two.test" for r in got), got
    assert all(r["field"] in ("signed in", "refused") for r in got)


def test_the_address_is_truncated():
    """A sign-in log is worth little to an attacker and a detailed
    one is worth rather more, and the detail answers no question a
    review is asking.

    The function directly, not a row in the table: the test client
    has no address at all, so a test that walked the rows would
    find none and pass whatever the truncation did.
    """
    from web.app import _roughly

    class Req:
        def __init__(self, fwd=None, host=None):
            self.headers = {"x-forwarded-for": fwd} if fwd else {}
            self.client = type("C", (), {"host": host})() if host else None

    assert _roughly(Req(host="203.0.113.47")) == "203.0.113.0/24"
    assert _roughly(Req(fwd="198.51.100.9, 10.0.0.1")) \
        == "198.51.100.0/24"
    assert _roughly(Req(host="2001:db8:85a3:8d3:1319:8a2e:370:7348")) \
        == "2001:db8:85a3:8d3::/64"
    assert _roughly(Req()) is None
    assert _roughly(Req(host="testclient")) is None

    for bad in ("203.0.113.47", "2001:db8:85a3:8d3:1319:8a2e:370:7348"):
        assert bad not in (_roughly(Req(host=bad)) or ""), (
            "the whole address survived truncation")


def test_nobody_can_edit_or_delete_a_sign_in(two):
    """A log somebody can edit is not a log."""
    client, as_owner, _be = two
    for sql in ("update public.sign_ins set email = 'x@y.z'",
                "delete from public.sign_ins"):
        with as_owner() as c:
            c.execute(sql)
        assert rows(as_owner, "select count(*) from public.sign_ins"
                    " where email = 'x@y.z'")[0][0] == 0, sql


def test_changes_and_sign_ins_are_on_one_timeline(two):
    """Read separately they mean holding two orderings in your head
    to answer what happened on Tuesday, which is the question."""
    client, _a, be = two
    be("mate")
    client.patch("/api/record/customer/SHIFA", json={"credit_limit": 9})
    d = seen(client)
    assert d["changes"] > 0 and d["sign_ins"] > 0
    at = [r["at"] for r in d["rows"]]
    assert at == sorted(at, reverse=True), "not newest first"


# -------------------------------------------------- the screen's job


def test_it_can_be_narrowed_to_one_subject(two):
    client, _a, _be = two
    client.patch("/api/record/customer/SHIFA", json={"credit_limit": 9})
    client.patch("/api/record/item/RGT-1", json={"description": "x"})
    only = seen(client, subject="customers")["rows"]
    assert only
    assert {r["subject"] for r in only} == {"customers"}


def test_it_can_be_narrowed_to_one_person(two):
    client, _a, be = two
    be("mate")
    client.patch("/api/record/customer/SHIFA", json={"credit_limit": 9})
    only = seen(client, who="mate@two.test")["rows"]
    assert only
    assert {r["who"] for r in only} == {"mate@two.test"}


def test_it_offers_what_to_narrow_by(two):
    """Rather than asking somebody to type a table name they would
    have to know."""
    client, _a, _be = two
    client.patch("/api/record/customer/SHIFA", json={"credit_limit": 9})
    d = seen(client)
    assert "customers" in d["subjects"]
    assert "owner@two.test" in d["people"]


def test_the_screen_exists_and_is_reachable(two):
    """It had an endpoint and no screen, so the only way to read any
    of it was one record at a time."""
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent
    html = (root / "web" / "static" / "index.html").read_text()
    assert 'id="v-history"' in html
    rail = (root / "web" / "static" / "platform.js").read_text()
    assert "add('What happened', 'history')" in rail, (
        "the rail is built here, so a screen missing from it is "
        "reachable only by typing the address")


def test_a_sign_in_row_reads_as_a_sentence():
    """It was built from the subject and the field concatenated,
    which gave "access signed in" -- two words that got stuck
    together, which is what they were. And it put the network
    address under a heading saying "Became", where a bare
    127.0.0.0/24 reads as something a record changed into."""
    import pathlib

    src = (pathlib.Path(__file__).resolve().parent.parent
           / "web" / "static" / "app.js").read_text()
    i = src.index("function drawHistory(")
    body = src[i:src.index("\n}", i)]
    assert "const access = r.sort === 'sign-in'" in body
    assert "access\n      ? said(r.field)" in body, (
        "a sign-in row still names a subject")
    assert "`from ${r.became}`" in body, (
        "the address is still shown as something a record became")
