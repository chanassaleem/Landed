"""Take a backup, put it back, and prove it came back whole.

A backup nobody has restored is a backup nobody has. The failure
is never that pg_dump produced no file -- it is that the file is
missing the half you only need on the day you need it, and the
first time anybody looks is the day the original is gone.

For this product the half that gets missed is not the rows. It is
the row-level security. A dump restored into a database where the
policies did not come back answers every query perfectly and
serves one customer's rows to another, and nothing about it looks
broken. So the check below counts rows AND counts policies, and
then reads a protected table as somebody who belongs to no
organisation to confirm they are told nothing.

    DATABASE_URL=... python tools/restore_check.py
    DATABASE_URL=... python tools/restore_check.py --keep

It writes the dump to a temporary file, restores it into a scratch
database beside the original, compares the two, and removes the
scratch unless --keep. It never touches the source.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from psycopg import conninfo

# Tables whose row counts have to match exactly. Not a fixed list:
# everything in public, read from the restored copy, so a table
# added next month is covered without anybody remembering.
COUNT_SQL = """
select table_name
  from information_schema.tables
 where table_schema = 'public' and table_type = 'BASE TABLE'
 order by table_name
"""


def run(cmd: list[str], env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, env=env, capture_output=True, text=True)


def counts(dsn: str) -> dict[str, int]:
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as con:
        tables = [r[0] for r in con.execute(COUNT_SQL).fetchall()]
        out = {}
        for t in tables:
            out[t] = con.execute(
                f'select count(*) from public."{t}"').fetchone()[0]
    return out


def guards(dsn: str) -> dict:
    """What has to come back besides the rows."""
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as con:
        return {
            "tables_with_rls": con.execute(
                "select count(*) from pg_tables where schemaname ="
                " 'public' and rowsecurity").fetchone()[0],
            "policies": con.execute(
                "select count(*) from pg_policies"
                " where schemaname = 'public'").fetchone()[0],
            "views": con.execute(
                "select count(*) from pg_views"
                " where schemaname = 'public'").fetchone()[0],
            "triggers": con.execute(
                "select count(*) from pg_trigger t"
                "  join pg_class c on c.oid = t.tgrelid"
                "  join pg_namespace n on n.oid = c.relnamespace"
                " where not t.tgisinternal"
                "   and n.nspname = 'public'").fetchone()[0],
            "functions": con.execute(
                "select count(*) from pg_proc p"
                "  join pg_namespace n on n.oid = p.pronamespace"
                " where n.nspname = 'app'").fetchone()[0],
            "indexes": con.execute(
                "select count(*) from pg_indexes"
                " where schemaname = 'public'").fetchone()[0],
        }


def a_stranger_sees_nothing(dsn: str) -> tuple[bool, str]:
    """Read a protected table as somebody who belongs to no
    organisation. This is the half a row count cannot check: a
    restore that brought the data and not the policies looks
    perfect until it is serving the wrong customer."""
    import psycopg

    nobody = uuid.uuid4()
    with psycopg.connect(dsn, autocommit=True) as con:
        try:
            with con.transaction():
                con.execute("set local role authenticated")
                con.execute(
                    "select set_config('request.jwt.claims', %s, true)",
                    (json.dumps({"sub": str(nobody),
                                 "role": "authenticated"}),))
                seen = con.execute(
                    "select count(*) from public.items").fetchone()[0]
        except Exception as exc:                     # noqa: BLE001
            text = str(exc)
            if "permission denied" in text:
                # Not a leak, and not a working restore either. The
                # grants to the `authenticated` role did not come
                # back, so the data is safe and the application
                # cannot read a row of it -- which looks identical
                # to a healthy restore until somebody signs in.
                return False, (
                    "the grants did not come back: the data is safe "
                    "and the application cannot read any of it "
                    f"({text.splitlines()[0][:120]})")
            return False, f"the probe could not run: {exc}"
    if seen:
        return False, (
            f"a user who belongs to no organisation can read {seen} "
            f"items: the rows came back and the policies did not")
    return True, "a stranger is shown nothing"


def check(dsn: str, *, keep: bool = False) -> dict:
    t0 = time.time()
    parts = conninfo.conninfo_to_dict(dsn)
    source = parts.get("dbname") or "postgres"
    scratch = f"restore_check_{int(time.time())}"
    admin = conninfo.make_conninfo(**{**parts, "dbname": "postgres"})
    target = conninfo.make_conninfo(**{**parts, "dbname": scratch})

    env = {**os.environ}
    if parts.get("password"):
        env["PGPASSWORD"] = str(parts["password"])

    out: dict = {"source": source, "scratch": scratch}
    tmp = Path(tempfile.mkdtemp()) / f"{source}.dump"

    # Custom format, so the restore can be parallel and selective.
    # Plain SQL is easier to read and is the format that quietly
    # drops things on a restore nobody checks.
    # Privileges are kept.
    #
    # --no-privileges makes a tidier dump and a useless restore:
    # the grants to the `authenticated` role go with it, so every
    # query comes back "permission denied for table items". Safe,
    # and indistinguishable from a working restore until somebody
    # tries to sign in. Ownership is dropped, because the owner on
    # a managed Postgres is not a role you control; the grants are
    # not.
    made = run(["pg_dump", "--format=custom", "--no-owner",
                "--file", str(tmp), dsn], env)
    if made.returncode != 0:
        out["ok"] = False
        out["where"] = "pg_dump"
        out["detail"] = made.stderr[-600:]
        return out
    out["dump_bytes"] = tmp.stat().st_size
    out["dump_seconds"] = round(time.time() - t0, 1)

    import psycopg

    with psycopg.connect(admin, autocommit=True) as con:
        con.execute(f'drop database if exists "{scratch}" with (force)')
        con.execute(f'create database "{scratch}"')

    t1 = time.time()
    back = run(["pg_restore", "--no-owner",
                "--dbname", target, str(tmp)], env)
    out["restore_seconds"] = round(time.time() - t1, 1)
    # pg_restore warns about roles and extensions it cannot recreate
    # and exits non-zero for them. The comparison below is what
    # decides whether the restore is good, not the exit code -- but
    # the output is kept, because a warning nobody reads is how a
    # missing extension becomes a missing index.
    out["restore_notes"] = [
        ln for ln in back.stderr.splitlines() if ln.strip()][-12:]

    try:
        before, after = counts(dsn), counts(target)
        out["tables"] = len(after)
        out["rows"] = sum(after.values())
        missing = sorted(set(before) - set(after))
        differing = {t: [before[t], after[t]] for t in before
                     if t in after and before[t] != after[t]}

        g_before, g_after = guards(dsn), guards(target)
        weaker = {k: [g_before[k], g_after[k]] for k in g_before
                  if g_after[k] < g_before[k]}
        out["guards"] = g_after

        safe, why = a_stranger_sees_nothing(target)
        out["stranger"] = why

        out["missing_tables"] = missing
        out["differing_counts"] = differing
        out["weaker_than_source"] = weaker
        out["ok"] = (not missing and not differing and not weaker
                     and safe)
    finally:
        if not keep:
            with psycopg.connect(admin, autocommit=True) as con:
                con.execute(
                    f'drop database if exists "{scratch}" with (force)')
            tmp.unlink(missing_ok=True)
        else:
            out["kept_at"] = str(tmp)

    out["seconds"] = round(time.time() - t0, 1)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true",
                    help="leave the scratch database and the dump file")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    dsn = os.environ.get("DATABASE_URL") or os.environ.get(
        "LANDED_TEST_DSN")
    if not dsn:
        print("set DATABASE_URL", file=sys.stderr)
        return 2

    got = check(dsn, keep=a.keep)
    if a.json:
        print(json.dumps(got, indent=2, default=str))
    else:
        print(f"{'restore of ' + got['source']:<28}"
              f"{'OK' if got.get('ok') else 'FAILED'}")
        for k in ("dump_bytes", "dump_seconds", "restore_seconds",
                  "tables", "rows", "stranger"):
            if k in got:
                v = got[k]
                v = f"{v:,}" if isinstance(v, int) else v
                print(f"  {k:<22}{v}")
        for k in ("guards",):
            if k in got:
                print(f"  {k:<22}"
                      + ", ".join(f"{a_}={b}"
                                  for a_, b in got[k].items()))
        for k in ("missing_tables", "differing_counts",
                  "weaker_than_source"):
            if got.get(k):
                print(f"  {k:<22}{got[k]}")
        if got.get("detail"):
            print(f"  {'detail':<22}{got['detail']}")
    return 0 if got.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
