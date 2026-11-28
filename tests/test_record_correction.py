"""Records could be created and never corrected.

Every record in this product was permanent from the moment it was
typed. A customer entered as "Shifa Trst", a credit limit with a zero
too many, payment terms agreed at 45 days and recorded as 30 -- the
only way round any of it was a second record under a slightly
different code, which is how a customer list comes to have four
Shifas in it and a stock report comes to be wrong in a way nobody can
explain.

Correcting is not the same as reversing, and the line between them is
the point of most of what is tested here. Master data -- a customer,
an item, a branch -- describes something that *is*, and when the
description is wrong you fix the description. A payment, a stock
movement, a receipt describe something that *happened*, and the fix
for a wrong one is a reversal that stays visible. An edit there would
make the original disappear, which is the one thing a book must never
do.
"""

from __future__ import annotations

import os

import pytest

psycopg = pytest.importorskip("psycopg")

from tests.test_approvals import rows, said, two  # noqa: F401

DSN = os.environ.get("LANDED_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="LANDED_TEST_DSN not set")


# ------------------------------------------------- correcting one


def test_a_typo_in_a_name_can_be_fixed(two):
    client, as_owner, _be = two
    r = client.patch("/api/record/customer/SHIFA",
                     json={"name": "Shifa International"})
    assert r.status_code == 200, r.text[:300]
    assert rows(as_owner, "select name from public.customers")[0][0] \
        == "Shifa International"


def test_only_the_fields_sent_change(two):
    """A form that loaded one field and submitted twelve blanks would
    quietly empty the other eleven."""
    client, as_owner, _be = two
    client.patch("/api/record/customer/SHIFA", json={"city": "Islamabad"})
    got = rows(as_owner, "select name, city, credit_limit"
               " from public.customers")[0]
    assert got[0] == "Shifa"
    assert got[1] == "Islamabad"
    assert float(got[2]) == 200000.00


def test_it_says_what_it_changed(two):
    client, _a, _be = two
    r = client.patch("/api/record/customer/SHIFA",
                     json={"city": "Lahore", "contact_name": "Dr Khan"})
    assert sorted(r.json()["changed"]) == ["city", "contact_name"]


def test_a_code_is_matched_however_it_is_typed(two):
    client, _a, _be = two
    assert client.patch("/api/record/customer/shifa",
                        json={"city": "Multan"}).status_code == 200


def test_a_field_that_does_not_exist_is_named(two):
    """Rather than silently ignored, which is how somebody comes to
    believe they have set something they have not."""
    client, _a, _be = two
    r = client.patch("/api/record/customer/SHIFA",
                     json={"discount_pct": 5})
    assert r.status_code == 400
    assert "discount_pct" in said(r)


def test_a_required_field_cannot_be_emptied(two):
    client, _a, _be = two
    r = client.patch("/api/record/customer/SHIFA", json={"name": ""})
    assert r.status_code == 400
    assert "cannot be emptied" in said(r)


def test_nothing_sent_is_refused_rather_than_called_a_change(two):
    client, _a, _be = two
    assert client.patch("/api/record/customer/SHIFA",
                        json={}).status_code == 400


def test_a_record_that_is_not_here_says_so(two):
    client, _a, _be = two
    r = client.patch("/api/record/customer/NOPE", json={"city": "Quetta"})
    assert r.status_code == 404
    assert "nope" in said(r)


def test_a_value_is_cleaned_the_way_it_is_on_the_way_in(two):
    """A field cleaned on creation and not on correction is a second
    set of rules, and the looser one wins."""
    client, as_owner, _be = two
    r = client.patch("/api/record/customer/SHIFA",
                     json={"contact_email": "  DR.KHAN@Shifa.PK  "})
    assert r.status_code == 200, r.text[:300]
    assert rows(as_owner, "select contact_email from"
                " public.customers")[0][0] == "dr.khan@shifa.pk"


def test_a_number_that_is_not_one_is_refused_in_words(two):
    client, _a, _be = two
    r = client.patch("/api/record/customer/SHIFA",
                     json={"payment_terms_days": "about a month"})
    assert r.status_code == 400
    assert "terms" in said(r)


def test_a_code_clash_is_reported_as_one(two):
    client, _a, _be = two
    client.post("/api/record/customer",
                json={"code": "AKU", "name": "Aga Khan"})
    r = client.patch("/api/record/customer/SHIFA", json={"code": "AKU"})
    assert r.status_code == 409
    assert "already in use" in said(r)


def test_an_item_can_be_corrected_too(two):
    client, as_owner, _be = two
    r = client.patch("/api/record/item/RGT-1",
                     json={"description": "Reagent, 100 tests"})
    assert r.status_code == 200, r.text[:300]
    assert rows(as_owner, "select description from public.items")[0][0] \
        == "Reagent, 100 tests"


# ------------------------------------- what is not corrected in place


def test_a_payment_is_not_edited(two):
    """It records something that happened. The fix for a wrong one is
    a reversal that stays visible, not an edit that makes the
    original disappear."""
    client, _a, _be = two
    client.post("/api/payment", json={"customer": "SHIFA",
                                      "amount": 1000})
    r = client.patch("/api/record/payment/anything", json={"amount": 1})
    assert r.status_code in (400, 404)


def test_a_cash_balance_is_not_corrected_in_place(two):
    """It is a reading on a date. A second reading is a new row, and
    the old one is how you tell what the balance did."""
    client, _a, _be = two
    r = client.patch("/api/record/cash_balance/x", json={"balance": 1})
    assert r.status_code == 400
    assert "happened" in said(r) or "reverse" in said(r)


def test_what_cannot_be_corrected_says_what_to_do_instead(two):
    client, _a, _be = two
    r = client.patch("/api/record/interaction/x", json={"note": "hi"})
    assert r.status_code == 400
    assert "reverse" in said(r).lower() or "again" in said(r)


# ------------------------------------------------------- the history


def test_a_correction_is_recorded_against_the_record(two):
    """Who changed it, when, and what it was before -- which is the
    whole reason an edit is safe to allow at all."""
    client, as_owner, _be = two
    client.patch("/api/record/customer/SHIFA",
                 json={"credit_limit": 350_000})
    seen = client.get("/api/history").json()["rows"]
    mine = [h for h in seen if h.get("field") == "credit_limit"]
    assert mine, f"the correction left no trace: {seen[:3]}"
    assert "200000" in str(mine[0]["was"])
    assert "350000" in str(mine[0]["became"])
    assert mine[0]["kind"] == "customers"
    assert "SHIFA" in str(mine[0]["record"]).upper()


def test_a_correction_names_the_person_who_made_it(two):
    client, _a, be = two
    be("mate")
    client.patch("/api/record/customer/SHIFA",
                 json={"payment_terms_days": 45})
    seen = client.get("/api/history").json()["rows"]
    assert any(h.get("who") == "mate@two.test"
               and h.get("field") == "payment_terms_days"
               for h in seen), seen[:3]
