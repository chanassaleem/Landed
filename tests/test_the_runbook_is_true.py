"""The runbook, checked against the product rather than trusted.

A runbook is read once, at two in the morning, by somebody who did
not build this. Every alarm in it names a reading, a screen or a
command, and every one of those is a thing that can be renamed or
removed by a change somewhere else -- at which point the document
is worse than nothing, because it sends somebody confidently to a
screen that is not there.
"""

from __future__ import annotations

import os
import pathlib
import re

import pytest

psycopg = pytest.importorskip("psycopg")

DSN = os.environ.get("LANDED_TEST_DSN")
ROOT = pathlib.Path(__file__).resolve().parent.parent
BOOK = (ROOT / "docs" / "RUNBOOK.md").read_text()


def test_it_exists_and_says_what_to_watch():
    assert "/health/book" in BOOK
    assert "/health/supabase" in BOOK
    for word in ("Alert on", "Do this", "Backups"):
        assert word in BOOK


def test_every_reading_it_names_is_one_the_endpoint_reports():
    """The table of alarms is written by hand and the readings are
    written in code, and nothing but this holds them together."""
    from web.app import BOOK_PROBES

    named = {name for name, _sql, _limit, _why in BOOK_PROBES}
    assert len(named) >= 7, named

    documented = set(re.findall(r"^\| `(\w+)` \|", BOOK, re.M))
    missing = named - documented
    assert not missing, (
        f"the endpoint reports {sorted(missing)} and the runbook "
        f"does not say what to do about them")
    invented = documented - named
    assert not invented, (
        f"the runbook names {sorted(invented)}, which nothing "
        f"reports")


def test_every_command_it_gives_can_be_run():
    for cmd, path in (
        ("tools/restore_check.py", ROOT / "tools" / "restore_check.py"),
        ("tools/migrate.py", ROOT / "tools" / "migrate.py"),
    ):
        assert cmd in BOOK
        assert path.exists(), f"{cmd} is in the runbook and not here"


# The screens the runbook sends somebody to. Listed rather than
# scraped out of the prose: a bold word is not a reliable marker
# for a screen name, and a test that guesses is one that fails on
# a sentence somebody emphasised.
SCREENS = ("Waiting", "Stocktake", "Landing", "Checks", "Sales",
           "What happened")


def test_every_screen_it_sends_somebody_to_exists():
    """A renamed screen turns the runbook into a document that
    confidently sends somebody somewhere that is not there."""
    rail = (ROOT / "web" / "static" / "platform.js").read_text()
    engine_ = (ROOT / "engine" / "platform.py").read_text()
    for name in SCREENS:
        assert f"**{name}**" in BOOK, (
            f"{name} is in this test and not in the runbook")
        assert (f"'{name}'" in rail or f'"{name}"' in engine_
                or f'name="{name}"' in engine_), (
            f"the runbook sends somebody to {name!r}, and nothing "
            f"in the product is called that")


@pytest.mark.skipif(not DSN, reason="LANDED_TEST_DSN not set")
def test_every_reading_is_a_query_that_runs():
    """A probe that cannot be read reports "could not be read",
    which is right at two in the morning and useless in a test:
    the endpoint answers 200 either way."""
    import web.app as webapp

    from web.app import BOOK_PROBES

    con = psycopg.connect(DSN, autocommit=True)
    try:
        for name, q, _limit, why in BOOK_PROBES:
            # Written by tools/migrate.py rather than by the
            # schema, so a database built straight from the .sql
            # files does not have it. The endpoint reports that as
            # "could not be read", which is the right answer at
            # two in the morning and not something to fail on here.
            if "schema_migrations" in q:
                continue
            try:
                con.execute(q).fetchone()
            except Exception as exc:                 # noqa: BLE001
                pytest.fail(f"{name}: {str(exc).splitlines()[0]}\n{q}")
            assert len(why) > 40, (
                f"{name} has no sentence saying what it means, so "
                f"an alert on it tells nobody anything")
    finally:
        con.close()


@pytest.mark.skipif(not DSN, reason="LANDED_TEST_DSN not set")
def test_one_unreadable_probe_does_not_silence_the_rest(two_health):
    """A monitoring endpoint whose whole purpose is to keep
    reporting when something is wrong went silent on all eight
    readings because one table was missing: the first failure
    aborted the transaction and every probe after it came back
    "current transaction is aborted". Each has its own savepoint
    now."""
    client = two_health
    d = client.get("/health/book").json()
    readable = [k for k, v in d["readings"].items()
                if v.get("value") is not None]
    assert len(readable) >= 6, d["readings"]
    assert d["ok"] is True
    # And a reading over its line is not an outage.
    assert client.get("/health/book").status_code == 200


@pytest.fixture
def two_health(monkeypatch):
    from tests.test_approvals import two as _unused   # noqa: F401
    import engine.db.supabase as sup
    import web.app as webapp
    from fastapi.testclient import TestClient
    from tests.test_people_api import RealDatabase

    class Service(RealDatabase):
        def as_service(self):
            return self.as_user("00000000-0000-0000-0000-000000000000")

    monkeypatch.setattr(sup, "database", lambda: Service(DSN, "x@y.z"))
    monkeypatch.setenv("LANDED_ENV", "dev")
    return TestClient(webapp.app)


def test_the_accounting_decision_is_written_down_and_bounded():
    """An "only if" on a review list is answered by deciding, and a
    decision nobody wrote down gets re-litigated one field at a
    time until it has been reversed by accident.

    The test is not about the prose. It is that the document names
    the line in both directions -- what stays and what does not --
    because a decision that only says no is one somebody argues
    with, and a decision that only says no to a list is one that
    gets worked around with the next item not on it.
    """
    doc = (ROOT / "docs" / "WHY-NOT-ACCOUNTING.md").read_text()
    assert "Where the line is" in doc
    for stays in ("reconciliations", "chart of accounts", "export"):
        assert stays in doc, stays
    for does_not in ("journals", "Period close", "Tax",
                     "statutory"):
        assert does_not.lower() in doc.lower(), does_not
    assert "the condition in the review is met" in doc, (
        "it reads as a permanent no rather than a decision with a "
        "condition on it")


def test_books_is_still_a_reconciliation_rather_than_a_ledger():
    """The decision above, as code. Books reconciles; it does not
    offer to post. A journal endpoint appearing is the moment that
    document stopped being true."""
    src = (ROOT / "web" / "app.py").read_text()
    for route in ("/api/journal", "/api/posting", "/api/period/close"):
        assert f'"{route}' not in src, (
            f"{route} exists, and docs/WHY-NOT-ACCOUNTING.md says "
            f"it does not")
