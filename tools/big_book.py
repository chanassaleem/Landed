"""Build a book the size of a real importer's, for timing.

The seed this product is developed against has four items and a
handful of movements, which is the right size for seeing whether a
screen works and no use at all for seeing whether it is usable. A
query that is instant on 40 rows and quadratic underneath looks
identical on that seed and times out on a customer.

The shape below is a medium Pakistani medical device importer after
three years: a few hundred lines, four branches, a ledger in six
figures. Built with generate_series rather than row by row, because
a seeder that takes twenty minutes is one nobody runs.

    DATABASE_URL=... python tools/big_book.py [--items 500] [--days 1095]
"""

from __future__ import annotations

import argparse
import os
import sys
import time

import psycopg


def build(dsn: str, *, items: int, branches: int, days: int,
          customers: int, suppliers: int,
          lines_a_day: int = 20) -> dict:
    con = psycopg.connect(dsn, autocommit=True)
    out: dict[str, int] = {}
    t0 = time.time()

    org = con.execute(
        "select id from public.organisations order by created_at limit 1"
    ).fetchone()
    if not org:
        raise SystemExit("no organisation here: run the seed first")
    org = org[0]

    def n(table: str) -> int:
        return con.execute(f"select count(*) from {table}").fetchone()[0]

    con.execute(
        "insert into public.locations (org_id, code, name, is_active)"
        " select %s, 'B' || lpad(g::text, 2, '0'),"
        "        'Branch ' || g, true"
        "   from generate_series(1, %s) g"
        " on conflict do nothing", (org, branches))

    con.execute(
        "insert into public.suppliers (org_id, code, name, country,"
        " currency, lead_time_days)"
        " select %s, 'SUP' || lpad(g::text, 4, '0'),"
        "        'Supplier ' || g, 'CN', 'USD', 30 + (g %% 60)"
        "   from generate_series(1, %s) g"
        " on conflict do nothing", (org, suppliers))

    con.execute(
        "insert into public.customers (org_id, code, name, city,"
        " payment_terms_days, credit_limit)"
        " select %s, 'CUS' || lpad(g::text, 5, '0'),"
        "        'Customer ' || g,"
        "        (array['Karachi','Lahore','Islamabad','Multan'])"
        "          [1 + (g %% 4)],"
        "        (array[30, 45, 60, 90])[1 + (g %% 4)],"
        "        250000 + (g %% 40) * 125000"
        "   from generate_series(1, %s) g"
        " on conflict do nothing", (org, customers))

    con.execute(
        "insert into public.items (org_id, sku, description, category,"
        " uom, lead_time_days, lead_time_days_std, list_price,"
        " is_clinical_critical, is_active)"
        " select %s, 'SKU' || lpad(g::text, 5, '0'),"
        "        'Item ' || g,"
        "        (array['reagent','consumable','spare','kit'])"
        "          [1 + (g %% 4)],"
        "        'each', 30 + (g %% 90), 4 + (g %% 12),"
        "        800 + (g %% 500) * 37,"
        "        (g %% 7 = 0), true"
        "   from generate_series(1, %s) g"
        " on conflict do nothing", (org, items))
    out["items"] = n("public.items")
    out["locations"] = n("public.locations")
    out["customers"] = n("public.customers")

    # Opening stock, so nothing goes negative when the sales land.
    con.execute(
        "insert into public.stock_movement (org_id, item_id,"
        " location_id, qty, unit_cost, reason, occurred_at)"
        " select %s, i.id, l.id, 4000, 500 + (random() * 400)::numeric,"
        "        'opening', current_date - %s"
        "   from public.items i cross join public.locations l"
        " on conflict do nothing", (org, days))

    # Three years of trading. One statement, so the planner does the
    # work rather than a Python loop doing it a row at a time.
    con.execute(
        "insert into public.stock_movement (org_id, item_id,"
        " location_id, qty, unit_cost, reason, occurred_at)"
        " select %s, i.id, l.id,"
        "        case when d %% 5 = 0 then (20 + (d %% 30))"
        "             else -(1 + (d %% 9)) end,"
        "        case when d %% 5 = 0"
        "             then 500 + (d %% 300)::numeric else null end,"
        "        case when d %% 5 = 0 then 'grn' else 'sale' end,"
        "        current_date - d"
        "   from generate_series(1, %s) d"
        "   join lateral ("
        "     select id from public.items"
        "      order by md5(id::text || d::text) limit %s) i on true"
        "   join lateral ("
        "     select id from public.locations"
        "      order by md5(id::text || d::text) limit 4) l on true",
        (org, days, lines_a_day))
    out["movements"] = n("public.stock_movement")

    con.execute(
        "insert into public.invoices (org_id, customer_id, location_id,"
        " invoice_no, invoice_date, due_date, amount, amount_paid)"
        " select %s, c.id, l.id,"
        "        'INV-' || lpad(d::text, 6, '0') || '-'"
        "          || substr(c.id::text, 1, 4),"
        "        current_date - d, current_date - d + 45,"
        "        50000 + (d %% 400) * 2500,"
        "        case when d %% 3 = 0 then 50000 + (d %% 400) * 2500"
        "             else 0 end"
        "   from generate_series(1, %s) d"
        "   join lateral ("
        "     select id from public.customers"
        "      order by md5(id::text || d::text) limit 3) c on true"
        "   join lateral ("
        "     select id from public.locations"
        "      order by md5(id::text || d::text) limit 1) l on true"
        " on conflict do nothing", (org, days))
    out["invoices"] = n("public.invoices")

    con.execute(
        "insert into public.purchase_orders (org_id, supplier_id,"
        " location_id, po_number, ordered_at, expected_at, currency,"
        " fx_rate, status)"
        " select %s, s.id, l.id, 'PO-' || lpad(d::text, 6, '0'),"
        "        current_date - d, current_date - d + 45, 'USD', 278,"
        "        case when d %% 4 = 0 then 'received'"
        "             else 'placed' end"
        "   from generate_series(1, %s) d"
        "   join lateral ("
        "     select id from public.suppliers"
        "      order by md5(id::text || d::text) limit 1) s on true"
        "   join lateral ("
        "     select id from public.locations"
        "      order by md5(id::text || d::text) limit 1) l on true"
        " on conflict do nothing", (org, days // 2))
    con.execute(
        "insert into public.po_lines (org_id, po_id, item_id,"
        " qty, unit_price)"
        " select %s, p.id, i.id, 100 + (random()*400)::int,"
        "        3 + (random() * 40)::numeric"
        "   from public.purchase_orders p"
        "   join lateral ("
        "     select id from public.items"
        "      order by md5(id::text || p.id::text) limit 3) i on true"
        " on conflict do nothing", (org,))
    out["orders"] = n("public.purchase_orders")
    out["order_lines"] = n("public.po_lines")

    con.execute("analyze")
    out["seconds"] = round(time.time() - t0, 1)
    con.close()
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--items", type=int, default=500)
    ap.add_argument("--branches", type=int, default=4)
    ap.add_argument("--days", type=int, default=1095)
    ap.add_argument("--customers", type=int, default=400)
    ap.add_argument("--suppliers", type=int, default=60)
    ap.add_argument("--lines-a-day", type=int, default=20)
    a = ap.parse_args()
    dsn = os.environ.get("DATABASE_URL") or os.environ.get("LANDED_TEST_DSN")
    if not dsn:
        print("set DATABASE_URL", file=sys.stderr)
        return 2
    got = build(dsn, items=a.items, branches=a.branches, days=a.days,
                customers=a.customers, suppliers=a.suppliers,
                lines_a_day=a.lines_a_day)
    for k, v in got.items():
        print(f"{k:>14}: {v:,}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
