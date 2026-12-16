"""Batch and expiry tracking on stock movements.

Against a real Postgres, because the views, triggers, and RLS policies
are part of what is being tested.
"""

from __future__ import annotations

import os
import uuid
from datetime import date, timedelta

import pytest

psycopg = pytest.importorskip("psycopg")

from engine.operations import NotAllowed, record, receive

DSN = os.environ.get("LANDED_TEST_DSN", "")
pytestmark = pytest.mark.skipif(not DSN, reason="no LANDED_TEST_DSN")


@pytest.fixture
def shop():
    """One item, one branch, empty shelf."""
    conn = psycopg.connect(DSN)
    cur = conn.cursor()
    cur.execute(
        "insert into auth.users (id, email) values "
        "(gen_random_uuid(), %s) returning id",
        (f"batch-{uuid.uuid4()}@example.test",))
    owner = cur.fetchone()[0]
    cur.execute(
        "insert into public.organisations (name, created_by) "
        "values ('Batch Co', %s) returning id", (owner,))
    org = cur.fetchone()[0]
    cur.execute(
        "insert into public.locations (org_id, code, name) "
        "values (%s, 'WH1', 'Warehouse 1')", (org,))
    cur.execute(
        "insert into public.items (org_id, sku, description, "
        "lead_time_days) values (%s,'TEST-1','Test item',30) "
        "returning id", (org,))
    item = cur.fetchone()[0]
    conn.commit()

    cur.execute("set local role authenticated")
    cur.execute(
        "select set_config('request.jwt.claims', %s, true)",
        ('{"sub": "%s", "role": "authenticated"}' % owner,))
    yield conn, cur, org, item

    conn.rollback()
    cur.execute("reset role")
    cur.execute("alter table public.stock_movement disable trigger all")
    cur.execute("delete from public.organisations where id = %s", (org,))
    cur.execute("delete from auth.users where id = %s", (owner,))
    cur.execute("alter table public.stock_movement enable trigger all")
    conn.commit()
    conn.close()


# -------------------------------------------------- record() with batch

def test_record_stores_batch_and_expiry(shop):
    _, cur, org, item = shop
    exp = date.today() + timedelta(days=180)
    result = record(cur, "TEST-1", "WH1", "opening", 50,
                    unit_cost=100, batch_number="LOT-A1", expiry_date=exp)
    assert result["recorded"]

    row = cur.execute(
        "select batch_number, expiry_date from public.stock_movement "
        "where item_id = %s order by created_at desc limit 1",
        (item,)).fetchone()
    assert row[0] == "LOT-A1"
    assert row[1] == exp


def test_record_without_batch_leaves_nulls(shop):
    _, cur, org, item = shop
    record(cur, "TEST-1", "WH1", "opening", 50, unit_cost=100)

    row = cur.execute(
        "select batch_number, expiry_date from public.stock_movement "
        "where item_id = %s order by created_at desc limit 1",
        (item,)).fetchone()
    assert row[0] is None
    assert row[1] is None


# -------------------------------------------------- receive() propagation

def test_receive_propagates_batch_to_movement(shop):
    _, cur, org, item = shop
    exp = date.today() + timedelta(days=90)
    result = receive(cur, "TEST-1", "WH1", 20, unit_cost=200,
                     batch="LOT-B2", expiry=exp)
    assert result["recorded"]

    row = cur.execute(
        "select batch_number, expiry_date from public.stock_movement "
        "where item_id = %s and reason = 'grn' "
        "order by created_at desc limit 1",
        (item,)).fetchone()
    assert row[0] == "LOT-B2"
    assert row[1] == exp


# -------------------------------------------------- stock_on_hand_by_batch view

def test_stock_on_hand_by_batch_view(shop):
    _, cur, org, item = shop
    exp_a = date.today() + timedelta(days=180)
    exp_b = date.today() + timedelta(days=60)

    record(cur, "TEST-1", "WH1", "opening", 30,
           unit_cost=100, batch_number="LOT-A", expiry_date=exp_a)
    record(cur, "TEST-1", "WH1", "opening", 20,
           unit_cost=100, batch_number="LOT-B", expiry_date=exp_b)

    rows = cur.execute(
        "select batch_number, on_hand, expiry_date "
        "from public.stock_on_hand_by_batch "
        "where item_id = %s order by batch_number",
        (item,)).fetchall()

    assert len(rows) == 2
    assert rows[0][0] == "LOT-A"
    assert float(rows[0][1]) == 30
    assert rows[0][2] == exp_a
    assert rows[1][0] == "LOT-B"
    assert float(rows[1][1]) == 20
    assert rows[1][2] == exp_b


def test_batch_view_excludes_zero_on_hand(shop):
    _, cur, org, item = shop
    exp = date.today() + timedelta(days=180)

    record(cur, "TEST-1", "WH1", "opening", 10,
           unit_cost=100, batch_number="LOT-X", expiry_date=exp)
    record(cur, "TEST-1", "WH1", "sale", 10,
           batch_number="LOT-X", expiry_date=exp)

    rows = cur.execute(
        "select batch_number from public.stock_on_hand_by_batch "
        "where item_id = %s and batch_number = 'LOT-X'",
        (item,)).fetchall()
    assert len(rows) == 0


# -------------------------------------------------- expiry_alert view

def test_expiry_alert_expired(shop):
    _, cur, org, item = shop
    past = date.today() - timedelta(days=5)

    record(cur, "TEST-1", "WH1", "opening", 15,
           unit_cost=100, batch_number="OLD", expiry_date=past)

    rows = cur.execute(
        "select urgency, days_to_expiry from public.expiry_alert "
        "where item_id = %s and batch_number = 'OLD'",
        (item,)).fetchall()
    assert len(rows) == 1
    assert rows[0][0] == "expired"
    assert rows[0][1] < 0


def test_expiry_alert_critical(shop):
    _, cur, org, item = shop
    soon = date.today() + timedelta(days=15)

    record(cur, "TEST-1", "WH1", "opening", 10,
           unit_cost=100, batch_number="SOON", expiry_date=soon)

    rows = cur.execute(
        "select urgency from public.expiry_alert "
        "where item_id = %s and batch_number = 'SOON'",
        (item,)).fetchall()
    assert len(rows) == 1
    assert rows[0][0] == "critical"


def test_expiry_alert_warning(shop):
    _, cur, org, item = shop
    medium = date.today() + timedelta(days=60)

    record(cur, "TEST-1", "WH1", "opening", 10,
           unit_cost=100, batch_number="MED", expiry_date=medium)

    rows = cur.execute(
        "select urgency from public.expiry_alert "
        "where item_id = %s and batch_number = 'MED'",
        (item,)).fetchall()
    assert len(rows) == 1
    assert rows[0][0] == "warning"


def test_expiry_alert_ok(shop):
    _, cur, org, item = shop
    far = date.today() + timedelta(days=200)

    record(cur, "TEST-1", "WH1", "opening", 10,
           unit_cost=100, batch_number="FAR", expiry_date=far)

    rows = cur.execute(
        "select urgency from public.expiry_alert "
        "where item_id = %s and batch_number = 'FAR'",
        (item,)).fetchall()
    assert len(rows) == 1
    assert rows[0][0] == "ok"


def test_expiry_alert_excludes_zero_stock(shop):
    _, cur, org, item = shop
    exp = date.today() + timedelta(days=10)

    record(cur, "TEST-1", "WH1", "opening", 5,
           unit_cost=100, batch_number="GONE", expiry_date=exp)
    record(cur, "TEST-1", "WH1", "sale", 5,
           batch_number="GONE", expiry_date=exp)

    rows = cur.execute(
        "select 1 from public.expiry_alert "
        "where item_id = %s and batch_number = 'GONE'",
        (item,)).fetchall()
    assert len(rows) == 0
