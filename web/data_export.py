"""Per-table CSV and JSON export for ad-hoc analysis.

The full xlsx export (engine/exporter.py) round-trips the import
workbook. This module complements it with lightweight, single-table
downloads for people who want to drop inventory into a spreadsheet,
pipe movements into a BI tool, or pull JSON into a script.

Every query runs through the signed-in user's own connection, so it
returns exactly what their RLS policies allow.
"""

from __future__ import annotations

import csv
import io
import json
from datetime import date, datetime
from typing import Any

from fastapi import Depends, Query
from fastapi.responses import Response, JSONResponse

def _serialise(v: Any) -> Any:
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if v is None:
        return None
    return v


def _csv_response(rows: list[dict], filename: str) -> Response:
    if not rows:
        return Response(
            content="",
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
    writer.writeheader()
    for row in rows:
        writer.writerow({k: _serialise(v) for k, v in row.items()})
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _json_response(rows: list[dict], filename: str) -> Response:
    body = json.dumps(
        [
            {k: _serialise(v) for k, v in row.items()}
            for row in rows
        ],
        ensure_ascii=False, indent=2,
    )
    return Response(
        content=body,
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _respond(rows: list[dict], name: str, fmt: str) -> Response:
    stamp = date.today().isoformat()
    if fmt == "json":
        return _json_response(rows, f"{name}-{stamp}.json")
    return _csv_response(rows, f"{name}-{stamp}.csv")


# -------------------------------------------------- exportable tables

TABLES: dict[str, dict] = {
    "inventory": {
        "label": "Stock on hand with item details",
        "sql": (
            "select i.sku, i.description, i.category, l.code as branch,"
            "       soh.on_hand, coalesce(ic.avg_unit_cost, 0) as unit_cost,"
            "       il.expiry_date"
            "  from public.stock_on_hand soh"
            "  join public.items i on i.id = soh.item_id"
            "  join public.locations l on l.id = soh.location_id"
            "  left join public.item_cost ic on ic.item_id = soh.item_id"
            "  left join public.item_locations il"
            "    on il.item_id = soh.item_id and il.location_id = soh.location_id"
            " where soh.on_hand <> 0 order by i.sku, l.code"
        ),
    },
    "movements": {
        "label": "Stock movement ledger",
        "sql": (
            "select i.sku, l.code as branch, m.qty, m.unit_cost,"
            "       m.reason, m.source_type, m.occurred_at,"
            "       m.batch_number, m.expiry_date, m.note"
            "  from public.stock_movement m"
            "  join public.items i on i.id = m.item_id"
            "  join public.locations l on l.id = m.location_id"
            " order by m.occurred_at desc"
        ),
    },
    "items": {
        "label": "Item catalogue",
        "sql": (
            "select i.sku, i.description, i.category, s.name as supplier,"
            "       i.uom, i.lead_time_days, i.lead_time_days_std,"
            "       i.is_clinical_critical, i.list_price, i.is_generic,"
            "       i.is_active"
            "  from public.items i"
            "  left join public.suppliers s on s.id = i.supplier_id"
            " order by i.sku"
        ),
    },
    "orders": {
        "label": "Purchase orders with lines",
        "sql": (
            "select po.po_number, i.sku, l.code as branch, s.name as supplier,"
            "       pl.qty, pl.unit_price, po.currency, po.fx_rate,"
            "       po.ordered_at, po.expected_at, po.status"
            "  from public.po_lines pl"
            "  join public.purchase_orders po on po.id = pl.po_id"
            "  join public.items i on i.id = pl.item_id"
            "  join public.locations l on l.id = po.location_id"
            "  left join public.suppliers s on s.id = po.supplier_id"
            " order by po.po_number, i.sku"
        ),
    },
    "receipts": {
        "label": "Goods receipts with batch and expiry",
        "sql": (
            "select g.grn_number, i.sku, l.code as branch,"
            "       gl.qty, gl.unit_price, gl.currency, gl.fx_rate,"
            "       gl.batch, gl.expiry_date, g.received_at,"
            "       po.po_number as po, sh.reference as shipment"
            "  from public.grn_lines gl"
            "  join public.goods_receipts g on g.id = gl.grn_id"
            "  join public.items i on i.id = gl.item_id"
            "  join public.locations l on l.id = g.location_id"
            "  left join public.purchase_orders po on po.id = g.po_id"
            "  left join public.shipment_lines sl on sl.grn_line_id = gl.id"
            "  left join public.shipments sh on sh.id = sl.shipment_id"
            " order by g.received_at desc, i.sku"
        ),
    },
    "customers": {
        "label": "Customer list",
        "sql": (
            "select code, name, city, is_public_sector, is_intercompany,"
            "       payment_terms_days, contact_name, contact_email"
            "  from public.customers order by code"
        ),
    },
    "invoices": {
        "label": "Sales invoices",
        "sql": (
            "select i.invoice_no, c.code as customer, l.code as branch,"
            "       i.invoice_date, i.due_date, i.amount, i.amount_paid"
            "  from public.invoices i"
            "  join public.customers c on c.id = i.customer_id"
            "  left join public.locations l on l.id = i.location_id"
            " order by i.invoice_date desc"
        ),
    },
    "suppliers": {
        "label": "Supplier list",
        "sql": (
            "select name, country, currency from public.suppliers"
            " order by name"
        ),
    },
    "expiry": {
        "label": "Expiry alerts (stock with expiry dates)",
        "sql": (
            "select i.sku, i.description, l.code as branch,"
            "       e.batch_number, e.expiry_date, e.on_hand,"
            "       e.days_to_expiry, e.urgency"
            "  from public.expiry_alert e"
            "  join public.items i on i.id = e.item_id"
            "  join public.locations l on l.id = e.location_id"
            " order by e.expiry_date"
        ),
    },
}


def register(app, require_dep=None):
    """Attach the export routes to the FastAPI app.

    require_dep is the ``require`` dependency from web/app.py -- passed
    in rather than imported, because importing app.py from here would
    be circular.
    """
    if require_dep is None:
        from web.app import require as require_dep

    @app.get("/api/export/tables")
    def list_exportable_tables(claims=Depends(require_dep)):
        """What can be exported, so a UI can list them."""
        return JSONResponse(
            {name: t["label"] for name, t in TABLES.items()}
        )

    @app.get("/api/export/{table}")
    def export_table(
        table: str,
        fmt: str = Query("csv", pattern="^(csv|json)$"),
        claims=Depends(require_dep),
    ):
        """One table as CSV or JSON.

        GET /api/export/inventory?fmt=csv
        GET /api/export/movements?fmt=json
        """
        if table not in TABLES:
            return JSONResponse(
                {"error": f"unknown table: {table}",
                 "available": list(TABLES.keys())},
                status_code=404,
            )

        from engine.db.supabase import NotConfigured, database

        try:
            with database().as_user(claims.user_id) as conn:
                cur = conn.cursor()
                cur.execute(TABLES[table]["sql"])
                cols = [desc[0] for desc in cur.description]
                rows = [dict(zip(cols, row)) for row in cur.fetchall()]
        except NotConfigured:
            return JSONResponse(
                {"error": "the database is not configured"}, 503
            )
        except Exception as exc:
            return JSONResponse(
                {"error": "the export could not be built",
                 "detail": str(exc)[:300]},
                500,
            )

        return _respond(rows, table, fmt)
