"""An invoice and the stock it is for were two unrelated things.

An invoice was a header -- a customer, a date, an amount. A sale was
a row in the stock ledger. Nothing joined them, so the book could say
four million invoiced and the shelf could say nothing left the
building, and both were internally consistent. You could invoice
goods you never shipped, ship goods you never invoiced, and no report
in the product would notice either.

For an importer that is not tidiness. The two questions the business
turns on -- what did we make on that order, and is the stock figure
real -- both need the join.

What is tested here is mostly that the two halves cannot come apart:
a line without its movement, a movement counted on two lines, an
invoice whose header disagrees with what is on it.
"""

from __future__ import annotations

import os

import pytest

psycopg = pytest.importorskip("psycopg")

from tests.test_approvals import rows, said, two  # noqa: F401

DSN = os.environ.get("LANDED_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="LANDED_TEST_DSN not set")


def raise_one(client, **kw):
    body = {"customer": "SHIFA", "branch": "KHI",
            "lines": [{"sku": "RGT-1", "qty": 10, "unit_price": 900}]}
    body.update(kw)
    return client.post("/api/invoice", json=body)


# ------------------------------------------------ the two halves


def test_an_invoice_takes_the_stock_off_the_shelf(two):
    """100 on the shelf, 10 invoiced, 90 left. Before this the two
    numbers had nothing to do with each other."""
    client, as_owner, _be = two
    r = raise_one(client)
    assert r.status_code == 200, r.text[:400]
    assert float(rows(as_owner, "select sum(qty) from"
                      " public.stock_movement")[0][0]) == 90.0
    assert rows(as_owner, "select count(*) from public.stock_movement"
                " where reason = 'sale'")[0][0] == 1


def test_the_line_carries_the_movement_that_took_them(two):
    client, as_owner, _be = two
    raise_one(client)
    got = rows(as_owner,
               "select l.qty, m.qty, m.reason from public.invoice_lines l"
               " join public.stock_movement m on m.id = l.movement_id")
    assert len(got) == 1
    assert float(got[0][0]) == 10.0
    assert float(got[0][1]) == -10.0
    assert got[0][2] == "sale"


def test_the_header_total_is_the_lines(two):
    client, as_owner, _be = two
    raise_one(client, lines=[
        {"sku": "RGT-1", "qty": 10, "unit_price": 900},
        {"sku": "RGT-1", "qty": 5, "unit_price": 800, "discount": 500}])
    amount = float(rows(as_owner, "select amount from"
                        " public.invoices order by created_at desc")[0][0])
    assert amount == 10 * 900 + 5 * 800 - 500


def test_neither_half_lands_without_the_other(two):
    """The second line has no such item. Nothing at all should be
    written -- not the header, not the first line, and not the stock
    movement the first line would have made."""
    client, as_owner, _be = two
    r = raise_one(client, lines=[
        {"sku": "RGT-1", "qty": 10, "unit_price": 900},
        {"sku": "GHOST", "qty": 1, "unit_price": 1}])
    assert r.status_code == 400
    assert "GHOST" in r.text
    assert rows(as_owner, "select count(*) from"
                " public.invoice_lines")[0][0] == 0
    assert rows(as_owner, "select count(*) from public.stock_movement"
                " where reason = 'sale'")[0][0] == 0
    assert rows(as_owner, "select count(*) from public.invoices"
                " where invoice_no like 'INV-2%%'")[0][0] == 0


def test_a_movement_cannot_be_sold_twice(two):
    """A correction that re-pointed a line at an existing movement
    would sell the same units twice and the ledger would still add
    up."""
    client, as_owner, _be = two
    raise_one(client)
    with pytest.raises(Exception) as caught:
        with as_owner() as c:
            c.execute(
                "insert into public.invoice_lines (org_id, invoice_id,"
                " item_id, location_id, qty, unit_price, movement_id)"
                " select org_id, invoice_id, item_id, location_id, qty,"
                " unit_price, movement_id from public.invoice_lines")
    assert "invoice_lines_one_movement_idx" in str(caught.value)


def test_a_line_cannot_exist_without_a_movement(two):
    client, as_owner, _be = two
    with pytest.raises(Exception) as caught:
        with as_owner() as c:
            c.execute(
                "insert into public.invoice_lines (org_id, invoice_id,"
                " item_id, location_id, qty, unit_price)"
                " select o.id, i.id, it.id, l.id, 1, 1"
                "   from public.organisations o, public.invoices i,"
                "        public.items it, public.locations l limit 1")
    assert "movement_id" in str(caught.value)


# ------------------------------------------------- what it refuses


def test_you_cannot_invoice_what_is_not_there(two):
    client, as_owner, _be = two
    r = raise_one(client, lines=[
        {"sku": "RGT-1", "qty": 500, "unit_price": 900}])
    assert r.status_code == 400
    assert "only 100" in said(r)
    assert rows(as_owner, "select count(*) from"
                " public.invoice_lines")[0][0] == 0


def test_an_invoice_with_no_lines_is_refused(two):
    client, _a, _be = two
    r = raise_one(client, lines=[])
    assert r.status_code == 400
    assert "line" in said(r)


def test_a_price_is_needed(two):
    client, _a, _be = two
    r = raise_one(client, lines=[{"sku": "RGT-1", "qty": 1}])
    assert r.status_code == 400
    assert "price" in said(r)


def test_a_zero_price_is_allowed_and_a_negative_one_is_not(two):
    """A free sample is real and is stated. A negative price is a
    credit note wearing a disguise."""
    client, _a, _be = two
    assert raise_one(client, lines=[
        {"sku": "RGT-1", "qty": 1, "unit_price": 0}]).status_code == 200
    bad = raise_one(client, lines=[
        {"sku": "RGT-1", "qty": 1, "unit_price": -5}])
    assert bad.status_code == 400


def test_a_discount_bigger_than_the_line_is_refused(two):
    client, _a, _be = two
    r = raise_one(client, lines=[
        {"sku": "RGT-1", "qty": 1, "unit_price": 100, "discount": 500}])
    assert r.status_code == 400
    assert "discount" in said(r)


def test_the_same_invoice_number_twice_is_refused(two):
    client, _a, _be = two
    assert raise_one(client, invoice_no="INV-SAME").status_code == 200
    again = raise_one(client, invoice_no="INV-SAME")
    assert again.status_code in (400, 409)
    assert "INV-SAME" in again.text


def test_sending_it_twice_records_it_once(two):
    """A lost reply or a double press must not take the stock off
    the shelf twice."""
    client, as_owner, _be = two
    body = {"customer": "SHIFA", "branch": "KHI", "client_ref": "once",
            "lines": [{"sku": "RGT-1", "qty": 10, "unit_price": 900}]}
    a = client.post("/api/invoice", json=body)
    b = client.post("/api/invoice", json=body)
    assert a.status_code == 200, a.text[:300]
    assert b.status_code == 200, b.text[:300]
    assert rows(as_owner, "select count(*) from"
                " public.invoice_lines")[0][0] == 1
    assert float(rows(as_owner, "select sum(qty) from"
                      " public.stock_movement")[0][0]) == 90.0


def test_two_invoices_at_once_cannot_oversell(two):
    """Both read the same on-hand figure, both find it sufficient,
    both insert -- and the shelf finishes negative with each
    transaction correct at the moment it looked."""
    import threading

    client, as_owner, _be = two
    out = []

    def sell():
        try:
            from engine.operations import raise_invoice
            with as_owner() as c:
                out.append(raise_invoice(
                    c, "SHIFA", "KHI",
                    [{"sku": "RGT-1", "qty": 80, "unit_price": 900}]))
        except Exception as exc:                     # noqa: BLE001
            out.append(exc)

    threads = [threading.Thread(target=sell) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert float(rows(as_owner, "select sum(qty) from"
                      " public.stock_movement")[0][0]) >= 0, out
    assert sum(1 for o in out if isinstance(o, Exception)) == 1, out


# ---------------------------------------------------------- margin


def test_the_margin_is_revenue_less_what_it_cost_to_land(two):
    client, as_owner, _be = two
    # 100 received at 500 each, so the landed cost is 500.
    with as_owner() as c:
        c.execute(
            "insert into public.stock_movement (org_id, item_id,"
            " location_id, qty, unit_cost, reason, occurred_at)"
            " select o.id, i.id, l.id, 100, 500, 'grn', current_date"
            "  from public.organisations o, public.items i,"
            "       public.locations l")
    raise_one(client, lines=[{"sku": "RGT-1", "qty": 10,
                              "unit_price": 900}])
    got = rows(as_owner,
               "select line_revenue, line_cost, margin, why_rough"
               "  from public.invoice_margin where lines > 0")
    assert len(got) == 1
    assert float(got[0][0]) == 9000.0
    assert float(got[0][1]) == 5000.0
    assert float(got[0][2]) == 4000.0
    assert got[0][3] is None


def test_an_imported_header_says_why_it_has_no_margin(two):
    """Rather than reporting a hundred per cent."""
    client, as_owner, _be = two
    got = rows(as_owner,
               "select margin, why_rough from public.invoice_margin"
               " where invoice_no = 'INV-1'")
    assert float(got[0][0]) == 0.0
    assert "no lines" in got[0][1]


def test_an_item_never_received_at_a_cost_is_named(two):
    """Its margin would be a hundred per cent, which is the figure a
    business acts on and the one most likely to be wrong.

    Not the same thing as a provisional cost, which means a known
    hole in a shipment's charges rather than no cost at all. The two
    have different fixes, so the view names them separately."""
    client, as_owner, _be = two
    with as_owner() as c:
        c.execute("insert into public.items (org_id, sku, description,"
                  " lead_time_days) select id, 'NEW-1', 'Never bought',"
                  " 30 from public.organisations")
        c.execute(
            "insert into public.stock_movement (org_id, item_id,"
            " location_id, qty, reason, occurred_at)"
            " select o.id, i.id, l.id, 20, 'opening', current_date"
            "  from public.organisations o, public.items i,"
            "       public.locations l where i.sku = 'NEW-1'")
    raise_one(client, lines=[{"sku": "NEW-1", "qty": 2,
                              "unit_price": 1000}])
    got = rows(as_owner, "select line_cost, why_rough"
               "  from public.invoice_margin where lines > 0")[0]
    assert float(got[0]) == 0.0
    assert got[1] is not None
    assert "never been received at a cost" in got[1]


# ------------------------------------------- the other direction


def test_stock_that_left_with_no_invoice_shows_up(two):
    """Unbilled revenue, a sample or a consignment -- which of the
    three is the business's question, but it could not be asked."""
    client, as_owner, _be = two
    client.post("/api/movement", json={
        "sku": "RGT-1", "branch": "KHI", "kind": "sale", "qty": 4,
        "note": "van stock"})
    got = rows(as_owner, "select sku, qty, note from"
               " public.sold_not_invoiced")
    assert len(got) == 1
    assert got[0][0] == "RGT-1"
    assert float(got[0][1]) == 4.0


def test_a_sale_raised_as_an_invoice_does_not_show_up_there(two):
    client, as_owner, _be = two
    raise_one(client)
    assert rows(as_owner, "select count(*) from"
                " public.sold_not_invoiced")[0][0] == 0


def test_the_screen_can_read_both(two):
    client, _a, _be = two
    raise_one(client)
    client.post("/api/movement", json={
        "sku": "RGT-1", "branch": "KHI", "kind": "sale", "qty": 2})
    r = client.get("/api/invoices")
    assert r.status_code == 200, r.text[:300]
    d = r.json()
    assert d["rows"], d
    assert any(x["lines"] > 0 for x in d["rows"])
    assert d["sold_not_invoiced"], d


def test_a_share_is_a_share_and_not_a_percentage(two):
    """Every column the screens format with pct multiplies by a
    hundred, so a field holding 93.2 was drawn as 9320.0% -- a figure
    so wrong it reads as a broken screen rather than a good margin.
    A field a pct column formats holds a share, and is named for it.
    """
    client, _a, _be = two
    raise_one(client, lines=[{"sku": "RGT-1", "qty": 1,
                              "unit_price": 1000}])
    row = [r for r in client.get("/api/invoices").json()["rows"]
           if r["lines"]][0]
    assert "margin_pct" not in row, (
        "a pct-formatted field named _pct is the trap, not the fix")
    assert 0 <= row["margin_share"] <= 1, row["margin_share"]


def test_no_screen_feeds_a_percentage_to_a_share_column(two):
    """Walked rather than remembered: a pct column is declared in
    platform.js and filled in modules.py, and the two drifting apart
    is invisible until somebody reads 9320% on a screen."""
    import pathlib
    import re

    root = pathlib.Path(__file__).resolve().parent.parent
    spec = (root / "web" / "static" / "platform.js").read_text()
    shares = set(re.findall(r"\['(\w+)', '[^']*', 'pct'\]", spec))
    assert shares, "no pct columns found -- did the spec move?"
    built = (root / "web" / "modules.py").read_text()
    found = 0
    for field in sorted(shares):
        for line in built.splitlines():
            # A dict literal, not an assignment -- the first version
            # of this required an "=" and so walked straight past
            # `"margin_share": round(100 * ...)`, which is the exact
            # line it exists to catch.
            if f'"{field}"' not in line:
                continue
            found += 1
            assert "100 *" not in line and "* 100" not in line, (
                f"{field} is drawn with pct, which multiplies by a "
                f"hundred, and is built as a percentage: {line.strip()}")
    assert found, (
        f"none of the pct columns {sorted(shares)} were found in "
        f"modules.py -- the scan is walking past what it checks")


def test_the_sales_screen_stops_saying_margin_is_impossible(two):
    """It said "margin per invoice needs invoice lines, which are not
    recorded yet" -- true when it was written and false the moment
    one was raised. A note that contradicts the column beside it is
    worse than no note."""
    client, _a, _be = two
    r = client.get("/api/module/sell")
    assert r.status_code == 200, r.text[:200]
    before = r.json()["data"]["note"]
    assert "not recorded yet" not in before or "No invoice here" in before

    raise_one(client)
    after = client.get("/api/module/sell").json()["data"]
    assert "not recorded yet" not in after["note"], after["note"]
    assert "1 invoice raised with lines" in after["note"], after["note"]
    with_lines = [x for x in after["rows"] if x["lines"]]
    assert len(with_lines) == 1
    assert with_lines[0]["margin"] is not None


def test_an_invoice_with_no_lines_carries_no_margin_rather_than_zero(two):
    """Zero margin and unknown margin are different facts, and a
    column showing 0 for both teaches people to ignore it."""
    client, _a, _be = two
    rows_ = client.get("/api/module/sell").json()["data"]["rows"]
    imported = [r for r in rows_ if r["invoice_no"] == "INV-1"][0]
    assert imported["lines"] == 0
    assert imported["margin"] is None
    assert imported["cost"] is None
    assert imported["margin_share"] is None
    assert "no lines" in imported["why_rough"]
