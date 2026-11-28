"""Both modules read well and neither could be written to.

The same gap purchase orders had: Equipment and Service each have a
screen that answers a real question, and no way to put anything on
it except the spreadsheet import. An importer who places analysers
and sells the reagents for them cannot answer whether a placement
has paid for itself if the placement was never recorded -- and that
question is the whole purpose of the equipment module.

Service is the same shape. The gap between hours spent and hours
billed is what service actually costs, and it is the number a
contract is priced from. A job nobody recorded is a cost that lands
somewhere else and gets blamed on something else.
"""

from __future__ import annotations

import os

import pytest

psycopg = pytest.importorskip("psycopg")

from tests.test_approvals import rows, said, two  # noqa: F401

DSN = os.environ.get("LANDED_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="LANDED_TEST_DSN not set")


def place(client, **kw):
    body = {"machine_key": "AN-1", "model": "Cobas c311",
            "customer_code": "SHIFA", "branch": "KHI",
            "placed_date": "2026-01-15", "capital_cost": 4_500_000,
            "contract_months": 36, "expected_monthly_tests": 900,
            "revenue_per_test": 180}
    body.update(kw)
    return client.post("/api/record/machine", json=body)


def job(client, **kw):
    body = {"job_no": "SV-1", "machine": "AN-1", "branch": "KHI",
            "opened_date": "2026-03-02", "labour_hours": 6,
            "labour_hours_billed": 4, "parts_cost": 12_000,
            "parts_charged": 18_000, "downtime_days": 1}
    body.update(kw)
    return client.post("/api/record/service_job", json=body)


# ------------------------------------------------------- placing one


def test_a_machine_can_be_placed_from_a_screen(two):
    client, as_owner, _be = two
    r = place(client)
    assert r.status_code == 200, r.text[:400]
    got = rows(as_owner,
               "select m.machine_key, m.model, m.capital_cost, c.code,"
               "       l.code from public.machines m"
               "  left join public.customers c on c.id = m.customer_id"
               "  left join public.locations l on l.id = m.location_id")
    assert len(got) == 1
    assert got[0][0] == "AN-1"
    assert got[0][1] == "Cobas c311"
    assert float(got[0][2]) == 4500000.00
    assert got[0][3] == "SHIFA"
    assert got[0][4] == "KHI"


def test_a_machine_standing_in_your_own_branch_needs_no_customer(two):
    client, as_owner, _be = two
    r = place(client, customer_code="")
    assert r.status_code == 200, r.text[:300]
    assert rows(as_owner, "select customer_id from"
                " public.machines")[0][0] is None


def test_a_customer_that_is_not_here_is_named(two):
    client, _a, _be = two
    r = place(client, customer_code="NOBODY")
    assert r.status_code == 400
    assert "nobody" in said(r)


def test_the_same_machine_code_twice_is_refused(two):
    client, _a, _be = two
    assert place(client).status_code == 200
    again = place(client)
    assert again.status_code == 409
    assert "already in use" in said(again)


def test_a_status_the_product_does_not_know_is_refused(two):
    client, _a, _be = two
    r = place(client, status="on fire")
    assert r.status_code == 400


def test_a_placement_can_be_corrected(two):
    """A capital cost typed with a zero too many makes recovery read
    as a tenth of itself for three years."""
    client, as_owner, _be = two
    place(client)
    r = client.patch("/api/record/machine/AN-1",
                     json={"capital_cost": 450_000, "status": "sold"})
    assert r.status_code == 200, r.text[:300]
    got = rows(as_owner, "select capital_cost, status, model"
               "  from public.machines")[0]
    assert float(got[0]) == 450000.00
    assert got[1] == "sold"
    assert got[2] == "Cobas c311", "the rest of the record moved"


# ---------------------------------------------------------- the jobs


def test_a_job_can_be_opened_against_a_machine(two):
    client, as_owner, _be = two
    place(client)
    r = job(client)
    assert r.status_code == 200, r.text[:400]
    got = rows(as_owner,
               "select j.job_no, m.machine_key, j.labour_hours,"
               "       j.labour_hours_billed, j.closed_date"
               "  from public.service_jobs j"
               "  left join public.machines m on m.id = j.machine_id")
    assert len(got) == 1
    assert got[0][0] == "SV-1"
    assert got[0][1] == "AN-1"
    assert float(got[0][2]) == 6.0
    assert float(got[0][3]) == 4.0
    assert got[0][4] is None, "a job just opened is not closed"


def test_a_job_is_closed_by_setting_the_date(two):
    client, as_owner, _be = two
    place(client)
    job(client)
    r = client.patch("/api/record/service_job/SV-1",
                     json={"closed_date": "2026-03-04",
                           "labour_hours": 9})
    assert r.status_code == 200, r.text[:300]
    got = rows(as_owner, "select closed_date, labour_hours"
               "  from public.service_jobs")[0]
    assert got[0].isoformat() == "2026-03-04"
    assert float(got[1]) == 9.0


def test_a_job_against_no_particular_machine_is_allowed(two):
    """A bench repair, or a visit to look at something that turned
    out to be nothing."""
    client, as_owner, _be = two
    r = job(client, machine="")
    assert r.status_code == 200, r.text[:300]
    assert rows(as_owner, "select machine_id from"
                " public.service_jobs")[0][0] is None


def test_a_machine_that_is_not_here_is_named(two):
    client, _a, _be = two
    r = job(client, machine="GHOST")
    assert r.status_code == 400
    assert "ghost" in said(r)


def test_a_job_needs_an_opened_date(two):
    client, _a, _be = two
    place(client)
    r = job(client, opened_date="")
    assert r.status_code == 400
    assert "opened" in said(r)


def test_warranty_work_bills_nothing_and_still_costs(two):
    """The hours are real whether or not anybody pays for them, and
    a product that recorded only billed hours would report warranty
    work as free."""
    client, as_owner, _be = two
    place(client)
    job(client, is_warranty=True, labour_hours_billed=0,
        parts_charged=0)
    got = rows(as_owner, "select is_warranty, labour_hours,"
               " labour_hours_billed, parts_cost, parts_charged"
               "  from public.service_jobs")[0]
    assert got[0] is True
    assert float(got[1]) == 6.0
    assert float(got[2]) == 0.0
    assert float(got[3]) == 12000.0
    assert float(got[4]) == 0.0


# --------------------------------------------- what the screens read


def test_the_equipment_screen_reads_what_was_placed(two):
    client, _a, _be = two
    place(client)
    d = client.get("/api/module/equipment").json()
    assert d["data"] is not None, d
    found = [r for r in d["data"]["rows"]
             if r.get("machine") == "AN-1" or r.get("machine_key") == "AN-1"]
    assert found, d["data"]["rows"][:2]


def test_the_service_screen_reads_the_job(two):
    """It reports per machine rather than per job, which is the
    right unit: one visit tells you nothing and four visits to the
    same analyser in a quarter tells you everything."""
    client, _a, _be = two
    place(client)
    job(client)
    d = client.get("/api/module/service").json()
    assert d["data"] is not None, d
    found = d["data"]["rows"]
    assert found, d["data"]
    assert found[0]["jobs"] == 1
    assert float(found[0]["labour_hours"]) == 6.0
    assert float(found[0]["labour_hours_unbilled"]) == 2.0, (
        "the gap between hours spent and hours billed is what "
        "service costs, and it is the number a contract is priced "
        "from")


def test_both_forms_are_offered_where_the_work_happens(two):
    """A form nobody can find is a form nobody uses. Walked from the
    records file rather than trusted: a spec with no module entry is
    reachable only by somebody who knows the URL."""
    import pathlib
    import re

    src = (pathlib.Path(__file__).resolve().parent.parent
           / "web" / "static" / "records.js").read_text()
    on = src[src.index("const ON_MODULE"):]
    on = on[:on.index("};")]
    for kind, module in (("machine", "equipment"),
                         ("service_job", "service"),
                         ("invoice", "sell")):
        assert re.search(rf"{module}: \[[^\]]*'{kind}'", on), (
            f"the {kind} form is not offered on the {module} screen")



def test_every_choice_a_form_offers_is_one_the_database_allows(two):
    """A list in the app wider than the check constraint behind it
    turns a refusal naming the field into "one of those values is
    not one this app allows", which does not say which value or
    what it should have been.

    Found by exactly that: the machine form offered Running,
    Standing idle and Written off, and the table allows placed,
    returned, sold and retired.
    """
    import re

    import web.app as webapp

    checked = 0
    with two[1]() as c:
        for kind, spec in webapp.RECORDS.items():
            for col, (_label, clean, _req) in spec["cols"].items():
                allowed = getattr(clean, "allowed", None)
                if not allowed:
                    continue
                got = c.execute(
                    "select pg_get_constraintdef(oid) from pg_constraint"
                    " where conrelid = %s::regclass and contype = 'c'"
                    "   and pg_get_constraintdef(oid) like %s",
                    (spec["table"], f"%{col}%")).fetchall()
                if not got:
                    continue
                checked += 1
                in_db = set(re.findall(r"'([a-z_]+)'::text", got[0][0]))
                extra = set(allowed) - in_db
                assert not extra, (
                    f"{kind}.{col} offers {sorted(extra)}, which the "
                    f"database refuses. It allows {sorted(in_db)}.")
    assert checked, "no constrained choice fields were found to check"


def test_a_shipment_can_be_booked_before_it_sails(two):
    """The form offered "Not shipped yet" and the table refused it,
    so the only honest alternative was to call a shipment in transit
    before it had moved. The gap is real: a supplier confirms, a
    container is booked, the money is committed and the goods have
    not left -- weeks, for an importer, and the period in which an
    order is most likely to be placed twice."""
    client, as_owner, _be = two
    r = client.post("/api/record/shipment", json={
        "reference": "SHP-NEW", "mode": "sea", "status": "booked"})
    assert r.status_code == 200, r.text[:300]
    assert rows(as_owner, "select status from public.shipments")[0][0] \
        == "booked"


def test_a_booked_shipment_can_be_received_against(two):
    """It was created and then absent from the one list it exists
    for, because that list named three of the four open states."""
    client, _a, _be = two
    client.post("/api/record/shipment", json={
        "reference": "SHP-NEW", "mode": "sea", "status": "booked"})
    plan = client.get("/api/receiving").json()
    assert any(s["reference"] == "SHP-NEW"
               for s in plan.get("shipments", [])), plan.get("shipments")


# ------------------------------------------- what a placement eats


def test_reagents_can_be_linked_to_a_placement(two):
    """The equipment screen's own explanation said to do this --
    "link the reagents this model takes to it, and the recovery
    follows from the sales already in the ledger" -- and there was
    no way to do it from anywhere."""
    client, as_owner, _be = two
    place(client)
    r = client.put("/api/machine/AN-1/reagents",
                   json={"skus": ["RGT-1"]})
    assert r.status_code == 200, r.text[:300]
    got = rows(as_owner,
               "select i.sku from public.item_machines im"
               "  join public.items i on i.id = im.item_id")
    assert [g[0] for g in got] == ["RGT-1"]


def test_the_whole_set_is_sent_so_one_can_be_taken_off(two):
    """A screen that can add but not remove is how a reagent linked
    to the wrong machine stays linked to it."""
    client, as_owner, _be = two
    place(client)
    with as_owner() as c:
        c.execute("insert into public.items (org_id, sku, description,"
                  " lead_time_days) select id, 'RGT-2', 'Other', 30"
                  "  from public.organisations")
    client.put("/api/machine/AN-1/reagents",
               json={"skus": ["RGT-1", "RGT-2"]})
    assert rows(as_owner, "select count(*) from"
                " public.item_machines")[0][0] == 2
    client.put("/api/machine/AN-1/reagents", json={"skus": ["RGT-2"]})
    got = rows(as_owner,
               "select i.sku from public.item_machines im"
               "  join public.items i on i.id = im.item_id")
    assert [g[0] for g in got] == ["RGT-2"]


def test_an_empty_list_unlinks_everything(two):
    client, as_owner, _be = two
    place(client)
    client.put("/api/machine/AN-1/reagents", json={"skus": ["RGT-1"]})
    r = client.put("/api/machine/AN-1/reagents", json={"skus": []})
    assert r.status_code == 200, r.text[:300]
    assert rows(as_owner, "select count(*) from"
                " public.item_machines")[0][0] == 0


def test_a_comma_separated_string_works_too(two):
    """Which is what the form sends, because that is how somebody
    types a short list."""
    client, as_owner, _be = two
    place(client)
    with as_owner() as c:
        c.execute("insert into public.items (org_id, sku, description,"
                  " lead_time_days) select id, 'RGT-2', 'Other', 30"
                  "  from public.organisations")
    r = client.put("/api/machine/AN-1/reagents",
                   json={"skus": " rgt-1 , RGT-2 "})
    assert r.status_code == 200, r.text[:300]
    assert rows(as_owner, "select count(*) from"
                " public.item_machines")[0][0] == 2


def test_an_item_that_is_not_here_takes_nothing_with_it(two):
    """One bad code in the list must not leave the machine linked to
    half of what was sent and unlinked from the rest."""
    client, as_owner, _be = two
    place(client)
    client.put("/api/machine/AN-1/reagents", json={"skus": ["RGT-1"]})
    r = client.put("/api/machine/AN-1/reagents",
                   json={"skus": ["RGT-1", "GHOST"]})
    assert r.status_code == 400
    assert "ghost" in said(r)
    got = rows(as_owner,
               "select i.sku from public.item_machines im"
               "  join public.items i on i.id = im.item_id")
    assert [g[0] for g in got] == ["RGT-1"], (
        "a refused change left the links half-applied")


def test_a_machine_that_is_not_here_says_so(two):
    client, _a, _be = two
    r = client.put("/api/machine/NOPE/reagents", json={"skus": []})
    assert r.status_code == 404
    assert "nope" in said(r)


def test_the_screen_shows_what_is_linked(two):
    """It told people to link them and then showed no sign of
    whether any were, so somebody who had just done it had no way to
    tell that it had worked."""
    client, _a, _be = two
    place(client)
    client.put("/api/machine/AN-1/reagents", json={"skus": ["RGT-1"]})
    d = client.get("/api/module/equipment").json()["data"]
    row = [r for r in d["rows"] if r["machine_key"] == "AN-1"][0]
    assert row["reagents"] == "RGT-1"


def test_a_shared_reagent_is_explained_as_one(two):
    """The screen told people to link the reagents, and when they
    had, still told them to link the reagents.

    A reagent that fits two placements at one branch cannot be
    credited to either -- a sale of it could have come off either
    machine, and crediting it to one would be a guess with two
    decimal places. That is the right behaviour and the wrong
    sentence: it sent somebody to do a thing they had already done,
    find it already done, and conclude the screen was broken.
    """
    client, as_owner, _be = two
    place(client)
    place(client, machine_key="AN-2")
    with as_owner() as c:
        c.execute("update public.items set list_price = 1200"
                  " where sku = 'RGT-1'")
        c.execute(
            "insert into public.stock_movement (org_id, item_id,"
            " location_id, qty, reason, occurred_at)"
            " select o.id, i.id, l.id, -5, 'sale', current_date - 20"
            "  from public.organisations o, public.items i,"
            "       public.locations l where i.sku = 'RGT-1'")
    for key in ("AN-1", "AN-2"):
        client.put(f"/api/machine/{key}/reagents",
                   json={"skus": ["RGT-1"]})

    rows_ = client.get("/api/module/equipment").json()["data"]["rows"]
    mine = [r for r in rows_ if r["machine_key"] in ("AN-1", "AN-2")]
    assert len(mine) == 2
    for r in mine:
        assert r["status"] == "UNMEASURED"
        assert "could have come off" in r["reason"], r["reason"]
        assert "Link the reagents this model takes" not in r["reason"], (
            "told to link reagents that are already linked")


def test_a_placement_with_nothing_linked_still_says_to_link_it(two):
    """The other branch of the same sentence, which is right when
    nothing is linked."""
    client, _a, _be = two
    place(client)
    rows_ = client.get("/api/module/equipment").json()["data"]["rows"]
    mine = [r for r in rows_ if r["machine_key"] == "AN-1"][0]
    assert "Link the reagents this model takes" in mine["reason"]
