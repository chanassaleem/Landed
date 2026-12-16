"""Tests for per-table CSV/JSON export.

These test the serialisation and response formatting without needing
a database connection. The endpoint integration is tested separately
in the Postgres-dependent tests.
"""

import csv
import io
import json
from datetime import date, datetime

from web.data_export import _csv_response, _json_response, _serialise, TABLES


def test_serialise_date():
    assert _serialise(date(2026, 3, 15)) == "2026-03-15"


def test_serialise_datetime():
    dt = datetime(2026, 3, 15, 10, 30, 0)
    assert _serialise(dt) == "2026-03-15T10:30:00"


def test_serialise_none():
    assert _serialise(None) is None


def test_serialise_passthrough():
    assert _serialise(42) == 42
    assert _serialise("hello") == "hello"


def test_csv_response_empty():
    resp = _csv_response([], "test.csv")
    assert resp.media_type == "text/csv"
    assert resp.body == b""


def test_csv_response_with_data():
    rows = [
        {"sku": "ABC-1", "qty": 10, "date": date(2026, 1, 1)},
        {"sku": "DEF-2", "qty": 20, "date": None},
    ]
    resp = _csv_response(rows, "stock.csv")
    assert "text/csv" in resp.media_type

    reader = csv.DictReader(io.StringIO(resp.body.decode()))
    parsed = list(reader)
    assert len(parsed) == 2
    assert parsed[0]["sku"] == "ABC-1"
    assert parsed[0]["qty"] == "10"
    assert parsed[0]["date"] == "2026-01-01"
    assert parsed[1]["date"] == ""


def test_json_response_with_data():
    rows = [
        {"sku": "ABC-1", "qty": 10, "cost": 150.5},
    ]
    resp = _json_response(rows, "stock.json")
    assert "application/json" in resp.media_type

    data = json.loads(resp.body)
    assert len(data) == 1
    assert data[0]["sku"] == "ABC-1"
    assert data[0]["qty"] == 10
    assert data[0]["cost"] == 150.5


def test_csv_content_disposition():
    resp = _csv_response([{"a": 1}], "my-export.csv")
    assert 'filename="my-export.csv"' in resp.headers["content-disposition"]


def test_json_content_disposition():
    resp = _json_response([{"a": 1}], "my-export.json")
    assert 'filename="my-export.json"' in resp.headers["content-disposition"]


def test_all_table_definitions_have_sql_and_label():
    for name, t in TABLES.items():
        assert "sql" in t, f"{name} missing sql"
        assert "label" in t, f"{name} missing label"
        assert isinstance(t["sql"], str)
        assert len(t["sql"]) > 20, f"{name} sql too short"


def test_expiry_table_exists():
    assert "expiry" in TABLES
    assert "expiry_alert" in TABLES["expiry"]["sql"]
