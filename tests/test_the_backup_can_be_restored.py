"""A backup nobody has restored is a backup nobody has.

The failure is never that pg_dump produced no file. It is that the
file is missing the half you only need on the day you need it, and
the first time anybody looks is the day the original is gone.

For this product that half is not the rows. It is the row-level
security and the grants behind it:

  - restored without its policies, the database answers every query
    perfectly and serves one customer's rows to another, and nothing
    about it looks broken;
  - restored without its grants, it denies everything, which is safe
    and indistinguishable from a healthy restore until somebody
    tries to sign in.

Both were found by writing this. The first draft passed
--no-privileges to pg_dump, which makes a tidier dump and a useless
restore.
"""

from __future__ import annotations

import os
import pathlib
import uuid

import pytest

psycopg = pytest.importorskip("psycopg")

DSN = os.environ.get("LANDED_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="LANDED_TEST_DSN not set")

ROOT = pathlib.Path(__file__).resolve().parent.parent
OWNER = uuid.uuid4()


@pytest.fixture(scope="module")
def a_book():
    """A small book with something in every shape that matters: a
    ledger, an audit row, a policy, a view and a trigger."""
    from psycopg import conninfo

    parts = conninfo.conninfo_to_dict(DSN)
    admin = conninfo.make_conninfo(**{**parts, "dbname": "postgres"})
    name = "landed_restore_src"
    with psycopg.connect(admin, autocommit=True) as con:
        con.execute(f'drop database if exists "{name}" with (force)')
        con.execute(f'create database "{name}"')
    dsn = conninfo.make_conninfo(**{**parts, "dbname": name})

    with psycopg.connect(dsn, autocommit=True) as con:
        for path in [ROOT / "supabase" / "tests" / "00_supabase_shim.sql",
                     *sorted((ROOT / "supabase" / "migrations")
                             .glob("*.sql"))]:
            con.execute(path.read_text())
        con.execute("insert into auth.users (id, email)"
                    " values (%s, 'keep@test')", (OWNER,))
        con.execute("insert into public.organisations (name, created_by)"
                    " values ('Kept Co', %s)", (OWNER,))
        con.execute("insert into public.locations (org_id, code, name)"
                    " select id, 'KHI', 'Karachi'"
                    "  from public.organisations")
        con.execute("insert into public.items (org_id, sku,"
                    " description, lead_time_days)"
                    " select id, 'RGT-1', 'Reagent', 30"
                    "  from public.organisations")
        con.execute(
            "insert into public.stock_movement (org_id, item_id,"
            " location_id, qty, unit_cost, reason, occurred_at)"
            " select o.id, i.id, l.id, 100, 500, 'opening',"
            "        current_date from public.organisations o,"
            "        public.items i, public.locations l")
        # An audit row, so the history is in the dump too.
        con.execute("update public.items set description = 'Reagent kit'")
    yield dsn
    with psycopg.connect(admin, autocommit=True) as con:
        con.execute(f'drop database if exists "{name}" with (force)')


@pytest.fixture(scope="module")
def restored(a_book):
    from tools.restore_check import check

    return check(a_book)


def test_the_restore_comes_back_whole(restored):
    assert restored["ok"], restored


def test_every_row_came_back(restored):
    assert not restored["missing_tables"], restored["missing_tables"]
    assert not restored["differing_counts"], restored["differing_counts"]
    assert restored["rows"] > 0


def test_the_policies_came_back(restored):
    """Rows without policies is the restore that looks perfect and
    serves one customer's data to another."""
    g = restored["guards"]
    assert g["policies"] > 80, g
    assert g["tables_with_rls"] > 20, g
    assert not restored["weaker_than_source"], \
        restored["weaker_than_source"]


def test_the_views_triggers_and_functions_came_back(restored):
    """Half the rules in this product are a view, a trigger or a
    function in the app schema -- the append-only ledger, the
    maker-checker constraint, the last-owner guard. A restore with
    the tables and none of those is a database with no rules."""
    g = restored["guards"]
    assert g["views"] > 10, g
    assert g["triggers"] > 15, g
    assert g["functions"] > 10, g


def test_a_stranger_is_shown_nothing_in_the_restored_copy(restored):
    """The check a row count cannot make."""
    assert "shown nothing" in restored["stranger"], restored["stranger"]


def test_it_finishes_in_a_time_somebody_would_actually_wait(restored):
    """A restore nobody runs because it takes an afternoon is a
    restore nobody runs."""
    assert restored["dump_seconds"] < 120, restored
    assert restored["restore_seconds"] < 300, restored


def test_it_leaves_nothing_behind(restored, a_book):
    """It runs against production. A verifier that litters scratch
    databases beside the live one is a verifier somebody switches
    off."""
    from psycopg import conninfo

    parts = conninfo.conninfo_to_dict(a_book)
    admin = conninfo.make_conninfo(**{**parts, "dbname": "postgres"})
    with psycopg.connect(admin, autocommit=True) as con:
        left = con.execute(
            "select count(*) from pg_database"
            " where datname like 'restore_check_%'").fetchone()[0]
    assert left == 0, f"{left} scratch databases were left behind"


def test_the_source_is_untouched(a_book):
    """It reads production. It must not write to it."""
    with psycopg.connect(a_book, autocommit=True) as con:
        assert con.execute(
            "select count(*) from public.stock_movement").fetchone()[0] == 1
        assert con.execute(
            "select description from public.items").fetchone()[0] \
            == "Reagent kit"


def test_it_keeps_the_grants(a_book):
    """--no-privileges makes a tidier dump and a useless restore:
    the grants to the authenticated role go with it, every query
    comes back "permission denied", and that is indistinguishable
    from a healthy restore until somebody tries to sign in.

    Found by writing the first draft of this with that flag.
    """
    src = (ROOT / "tools" / "restore_check.py").read_text()
    i = src.index('"pg_dump"')
    j = src.index("]", i)
    assert "--no-privileges" not in src[i:j], (
        "the dump drops its grants, so the restored copy denies "
        "every query")


def test_the_stranger_probe_catches_a_restore_with_no_policies(a_book):
    """The test above cannot fail while the restore is healthy, so
    it says nothing about whether the probe works. This makes the
    thing it is looking for: a database with the rows and without
    the policies, which is what a restore that dropped them looks
    like, and which answers every query perfectly.
    """
    from psycopg import conninfo

    from tools.restore_check import a_stranger_sees_nothing

    safe, why = a_stranger_sees_nothing(a_book)
    assert safe, why

    parts = conninfo.conninfo_to_dict(a_book)
    admin = conninfo.make_conninfo(**{**parts, "dbname": "postgres"})
    name = "landed_restore_leak"
    with psycopg.connect(admin, autocommit=True) as con:
        con.execute(f'drop database if exists "{name}" with (force)')
        con.execute(f'create database "{name}" template "'
                    + str(parts["dbname"]) + '"')
    leaky = conninfo.make_conninfo(**{**parts, "dbname": name})
    try:
        with psycopg.connect(leaky, autocommit=True) as con:
            con.execute("alter table public.items disable row level"
                        " security")
        safe, why = a_stranger_sees_nothing(leaky)
        assert not safe, (
            "a stranger could read every item and the probe said "
            "the restore was fine")
        assert "the policies did not" in why, why
    finally:
        with psycopg.connect(admin, autocommit=True) as con:
            con.execute(f'drop database if exists "{name}" with (force)')


def test_the_probe_tells_a_missing_grant_from_a_missing_policy(a_book):
    """They look the same from a row count and mean opposite
    things: one is a database nobody can read, the other is one
    anybody can."""
    from psycopg import conninfo

    from tools.restore_check import a_stranger_sees_nothing

    parts = conninfo.conninfo_to_dict(a_book)
    admin = conninfo.make_conninfo(**{**parts, "dbname": "postgres"})
    name = "landed_restore_nogrant"
    with psycopg.connect(admin, autocommit=True) as con:
        con.execute(f'drop database if exists "{name}" with (force)')
        con.execute(f'create database "{name}" template "'
                    + str(parts["dbname"]) + '"')
    bare = conninfo.make_conninfo(**{**parts, "dbname": name})
    try:
        with psycopg.connect(bare, autocommit=True) as con:
            con.execute("revoke all on public.items from authenticated")
        safe, why = a_stranger_sees_nothing(bare)
        assert not safe
        assert "grants did not come back" in why, why
        assert "the policies did not" not in why, why
    finally:
        with psycopg.connect(admin, autocommit=True) as con:
            con.execute(f'drop database if exists "{name}" with (force)')
