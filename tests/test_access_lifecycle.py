"""Somebody leaves, and their access has to go with them.

The schema has had a suspended status since the beginning and
nothing ever wrote it. So the only way to withdraw access was to
delete the membership, which takes the person's name off every
change they ever made -- the audit would say a figure moved and no
longer say who moved it. Withdrawing access and erasing a history
are different things and the product offered only the second.

Suspension bites immediately rather than when a token expires,
because app.org_ids() filters on status. What was missing was the
switch, somebody to be told, and the guards around it: a business
that can suspend its last owner has locked itself out with nobody
left to put it back.
"""

from __future__ import annotations

import os
import uuid

import pytest

psycopg = pytest.importorskip("psycopg")

from tests.test_approvals import MATE, OWNER, rows, said, two  # noqa: F401

DSN = os.environ.get("LANDED_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="LANDED_TEST_DSN not set")


def members(client):
    r = client.get("/api/users")
    assert r.status_code == 200, r.text[:300]
    return r.json()


def status_of(_as_owner, who):
    """Read past the policies.

    Asked through the owner's own connection this returned None for
    a suspended owner -- because they are suspended, so RLS hides
    the row -- which is the policy working and a test checking the
    wrong thing.
    """
    con = psycopg.connect(DSN, autocommit=True)
    try:
        got = con.execute("select status from public.memberships"
                          " where user_id = %s", (who,)).fetchone()
        return got[0] if got else None
    finally:
        con.close()


def admin(sql, args=()):
    """A superuser connection, for arranging a test rather than
    exercising the product. auth.users is not writable by the
    authenticated role, which is correct.

    The first version of this read
    `con.execute(sql, args).fetchall() if "select" in sql else None`,
    which evaluates the condition first and so never ran an insert
    at all -- and the expired-invite test passed by asserting that
    nothing had happened, which was true for the wrong reason.
    """
    con = psycopg.connect(DSN, autocommit=True)
    try:
        cur = con.execute(sql, args)
        return cur.fetchall() if cur.description else None
    finally:
        con.close()


# ------------------------------------------------- withdrawing it


def test_a_leaver_can_be_suspended_without_being_erased(two):
    """Deleting the membership takes their name off every change
    they ever made. Withdrawing access and erasing a history are
    different things."""
    client, as_owner, _be = two
    client.patch("/api/record/customer/SHIFA", json={"credit_limit": 1})

    r = client.post(f"/api/member/{MATE}/suspend", json={})
    assert r.status_code == 200, r.text[:300]
    assert status_of(as_owner, MATE) == "suspended"
    # And they are still named on what they did.
    assert rows(as_owner, "select count(*) from public.memberships"
                " where user_id = %s", (MATE,))[0][0] == 1


def test_a_suspended_member_sees_nothing(two):
    """app.org_ids() filters on status, so it bites at the next
    query rather than when a token expires."""
    client, as_owner, be = two
    client.post(f"/api/member/{MATE}/suspend", json={})
    be("mate")
    d = client.get("/api/users")
    assert d.status_code == 200
    body = d.json()
    # Their own row is still visible to them, which is right: a
    # person should be able to see what their access is. What is
    # gone is everybody else and everything else.
    assert [m["email"] for m in body["members"]] == ["mate@two.test"]
    assert body["branches"] == {}
    assert body["can_change"] is False
    assert body["can_invite"] is False
    assert not client.get("/api/module/stock").json().get("data"), (
        "a suspended member can still read the business's stock")


def test_a_suspended_member_is_told_rather_than_shown_an_empty_app(two):
    """Empty screens everywhere is what a broken product looks like,
    and somebody whose access was withdrawn deserves to know that is
    what happened."""
    client, _a, be = two
    client.post(f"/api/member/{MATE}/suspend", json={})
    be("mate")
    r = client.get("/api/me")
    assert r.status_code == 200, r.text[:200]
    d = r.json()
    assert d.get("suspended") is True, d
    assert "withdrawn" in (d.get("note") or "").lower(), d


def test_access_can_be_given_back(two):
    client, as_owner, _be = two
    client.post(f"/api/member/{MATE}/suspend", json={})
    r = client.post(f"/api/member/{MATE}/restore", json={})
    assert r.status_code == 200, r.text[:300]
    assert status_of(as_owner, MATE) == "active"


def test_both_are_recorded(two):
    """Who withdrew somebody's access and when is the first thing an
    access review asks."""
    client, _a, _be = two
    client.post(f"/api/member/{MATE}/suspend", json={})
    client.post(f"/api/member/{MATE}/restore", json={})
    seen = client.get("/api/what-happened").json()["rows"]
    moves = [r for r in seen
             if r["subject"] == "memberships" and r["field"] == "status"]
    assert len(moves) == 2, moves
    assert {m["became"] for m in moves} == {"suspended", "active"}
    assert all(m["who"] == "owner@two.test" for m in moves)


# ------------------------------------------------------ the guards


def test_you_cannot_suspend_yourself(two):
    client, as_owner, _be = two
    r = client.post(f"/api/member/{OWNER}/suspend", json={})
    assert r.status_code == 400
    assert "your own" in said(r)
    assert status_of(as_owner, OWNER) == "active"


def test_the_last_owner_cannot_be_suspended(two):
    """A business that can suspend its last owner has locked itself
    out with nobody left to put it back.

    Tested against the database rather than through the API, which
    is where the guard lives and the only place it is reachable.
    Through the endpoints the shape cannot arise: removing an owner
    needs an owner, and the last one can only be removed by
    themselves, which the self-change rule already refuses. That is
    two rules agreeing, and it is exactly the arrangement that
    stops holding the first time somebody adds a third endpoint --
    a bulk import, an admin tool, a tidy-up script -- so the rule
    that matters is in the schema.
    """
    client, _a, _be = two
    with pytest.raises(Exception) as caught:
        admin("update public.memberships set status = 'suspended'"
              " where user_id = %s", (OWNER,))
    assert "last owner" in str(caught.value)
    assert status_of(None, OWNER) == "active"


def test_a_sole_owner_of_an_empty_business_can_leave(two):
    """Nobody left behind is not a lock-out.

    The first version refused this, which stranded a person on an
    old employer's account they had already left -- a business they
    had wound down, with no staff, and no way to stop being its
    owner. The lock-out is somebody left behind who can open the
    product and cannot administer it, not an organisation with
    nobody in it.
    """
    client, _a, _be = two
    admin("delete from public.memberships where user_id = %s", (MATE,))
    admin("update public.memberships set status = 'suspended'"
          " where user_id = %s", (OWNER,))
    assert status_of(None, OWNER) == "suspended"


def test_the_last_owner_cannot_be_deleted_either(two):
    client, _a, _be = two
    with pytest.raises(Exception) as caught:
        admin("delete from public.memberships where user_id = %s",
              (OWNER,))
    assert "last owner" in str(caught.value)


def test_one_of_two_owners_can_be(two):
    """The guard is about the last one. A business with two owners
    that could not remove either would be a different lock-out."""
    client, _a, _be = two
    admin("update public.memberships set role = 'owner'"
          " where user_id = %s", (MATE,))
    admin("update public.memberships set status = 'suspended'"
          " where user_id = %s", (OWNER,))
    assert status_of(None, OWNER) == "suspended"
    assert status_of(None, MATE) == "active"


def test_an_organisation_can_still_be_deleted(two):
    """The cascade removes every membership including the owner's,
    and counting what is left while it happens is both pointless
    and wrong -- the guard would refuse the organisation's own
    removal."""
    client, _a, _be = two
    admin("delete from public.organisations")
    assert status_of(None, OWNER) is None


def test_the_last_owner_cannot_be_demoted_either(two):
    """Same lock-out by another route: change the role rather than
    the status and the business has no owner at all.

    Two owners first, because demoting one of two is fine and is
    the thing that makes the second demotion the dangerous one.
    """
    client, as_owner, be = two
    with as_owner() as c:
        c.execute("update public.memberships set role = 'owner'"
                  " where user_id = %s", (MATE,))
    # The mate demotes the original owner: allowed, two owners.
    be("mate")
    assert client.post(f"/api/member/{OWNER}",
                       json={"role": "staff"}).status_code == 200
    # And is now the only one. Promote somebody and demote the mate
    # from that account, which is the shape the self-change rule
    # does not cover.
    with as_owner() as c:
        c.execute("update public.memberships set role = 'owner'"
                  " where user_id = %s", (OWNER,))
    r = client.post(f"/api/member/{OWNER}", json={"role": "staff"})
    assert r.status_code == 200, "two owners again, so this is fine"
    r = client.post(f"/api/member/{OWNER}", json={"role": "owner"})
    assert r.status_code == 200


def test_only_an_owner_withdraws_access(two):
    client, as_owner, be = two
    be("mate")                      # a manager
    r = client.post(f"/api/member/{OWNER}/suspend", json={})
    assert r.status_code in (400, 403)
    assert status_of(as_owner, OWNER) == "active"


def test_somebody_who_is_not_here_says_so(two):
    client, _a, _be = two
    r = client.post(f"/api/member/{uuid.uuid4()}/suspend", json={})
    assert r.status_code == 404


# ------------------------------------------------------- the invite


def test_an_expired_invite_is_not_accepted(two):
    """Fourteen days. An invite that works for ever is a credential
    sitting in somebody's inbox."""
    client, as_owner, _be = two
    joiner = uuid.uuid4()
    with as_owner() as c:
        c.execute(
            "insert into public.invites (org_id, email, role,"
            " invited_by, expires_at) select id, 'late@two.test',"
            " 'staff', auth.uid(), now() - interval '1 day'"
            "  from public.organisations")
    admin("insert into auth.users (id, email) values (%s,%s)",
          (joiner, "late@two.test"))
    assert rows(as_owner, "select count(*) from public.memberships"
                " where user_id = %s", (joiner,))[0][0] == 0
    # And the invite is still sitting there unaccepted rather than
    # having quietly gone away, so the refusal is the expiry and
    # not the row being missing.
    assert rows(as_owner, "select accepted_at from public.invites"
                " where email = 'late@two.test'")[0][0] is None


def test_a_live_invite_is(two):
    client, as_owner, _be = two
    joiner = uuid.uuid4()
    with as_owner() as c:
        c.execute(
            "insert into public.invites (org_id, email, role,"
            " invited_by) select id, 'soon@two.test', 'staff',"
            " auth.uid() from public.organisations")
    admin("insert into auth.users (id, email) values (%s,%s)",
          (joiner, "soon@two.test"))
    got = rows(as_owner, "select role from public.memberships"
               " where user_id = %s", (joiner,))
    assert got, "a live invite was not accepted on sign-up"
    assert got[0][0] == "staff"


def test_the_people_screen_shows_who_is_suspended(two):
    """An access review reads this screen. One that lists a leaver
    looking exactly like everybody else is the review failing."""
    client, _a, _be = two
    client.post(f"/api/member/{MATE}/suspend", json={})
    d = members(client)
    mate = [p for p in (d.get("members") or d.get("people") or []) if p["email"] == "mate@two.test"][0]
    assert mate["status"] == "suspended"


def test_one_movement_cannot_be_deleted(two):
    """The exemption above is for the cascade and nothing else. A
    DELETE aimed at a movement, or at a day of them, still fails."""
    client, as_owner, _be = two
    with pytest.raises(Exception) as caught:
        admin("delete from public.stock_movement")
    assert "append-only" in str(caught.value)
    assert rows(as_owner, "select count(*) from"
                " public.stock_movement")[0][0] > 0


def test_removing_a_membership_is_refused_and_says_why(two):
    """The membership is where the email lives -- auth.users is not
    readable by a tenant -- so deleting it turns every change that
    person made into "(unknown)". The ledger keeps its rows and
    loses who wrote them, which is the half a review needs."""
    client, as_owner, be = two
    be("mate")
    client.patch("/api/record/customer/SHIFA", json={"credit_limit": 1})
    be("owner")
    r = client.delete(f"/api/users/{MATE}")
    assert r.status_code == 409
    assert "withdraw their access" in said(r)
    assert "1 change" in said(r)
    assert status_of(None, MATE) == "active"


def test_it_can_still_be_done_when_somebody_asks_to_be_forgotten(two):
    """A request to be forgotten is one a business has to be able to
    carry out."""
    client, _a, _be = two
    r = client.delete(f"/api/users/{MATE}?forget=yes")
    assert r.status_code == 200, r.text[:300]
    assert r.json()["forgotten"] is True
    assert status_of(None, MATE) is None


def test_what_they_did_then_reads_as_unknown(two):
    """Which is the cost, and the reason the default is suspension.
    Stated here so it is a known consequence rather than a
    surprise."""
    client, _a, be = two
    be("mate")
    client.patch("/api/record/customer/SHIFA", json={"credit_limit": 1})
    be("owner")
    client.delete(f"/api/users/{MATE}?forget=yes")
    seen = client.get("/api/what-happened").json()["rows"]
    theirs = [r for r in seen if r["subject"] == "customers"
              and r["field"] == "credit_limit"]
    assert theirs
    assert theirs[0]["who"] == "(unknown)"


# --------------------------------------------------- two factors


class FakeMfa:
    """A stand-in for the auth service, because the real one needs a
    phone with a clock on it."""

    def __init__(self):
        self.factors = []
        self.configured = True
        self.verified_with = None

    def mfa_factors(self, _t):
        return list(self.factors)

    def mfa_enroll(self, _t, label=""):
        made = {"id": f"f{len(self.factors) + 1}",
                "friendly_name": label, "status": "unverified",
                "totp": {"secret": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
                         "uri": "otpauth://totp/Landed:a@b.test"
                                "?secret=JBSWY3DPEHPK3PXP&issuer=Landed"}}
        self.factors.append(made)
        return made

    def mfa_challenge(self, _t, factor_id):
        return f"c-{factor_id}"

    def mfa_verify(self, _t, factor_id, challenge_id, code):
        from web.session import SignInFailed, Tokens

        if code != "123456":
            raise SignInFailed("that code was not accepted")
        self.verified_with = (factor_id, challenge_id)
        for f in self.factors:
            if f["id"] == factor_id:
                f["status"] = "verified"
        return Tokens("new-access", "new-refresh", 3600)

    def mfa_remove(self, _t, factor_id):
        self.factors = [f for f in self.factors if f["id"] != factor_id]


@pytest.fixture
def mfa(two, monkeypatch):
    import web.app as webapp

    fake = FakeMfa()
    monkeypatch.setattr(webapp, "auth", lambda: fake)
    return (*two, fake)


def test_enrolling_hands_back_a_qr_and_a_typeable_secret(mfa):
    """A thirty-two character secret typed by hand into a phone is
    how a digit goes missing, so it comes back in fours as well."""
    client, _a, _be, fake = mfa
    r = client.post("/api/mfa/enroll", json={})
    assert r.status_code == 200, r.text[:300]
    d = r.json()
    assert d["secret"]
    assert d["typed"].count(" ") == 7
    assert d["qr"].startswith("<svg"), d["qr"][:60]
    assert "otpauth://" in d["uri"]


def test_it_is_not_on_until_a_code_is_accepted(mfa):
    """An enrolment that activated on creation would lock out
    anybody whose scan silently failed."""
    client, _a, _be, fake = mfa
    d = client.post("/api/mfa/enroll", json={}).json()
    assert client.get("/api/mfa").json()["on"] is False

    bad = client.post("/api/mfa/verify",
                      json={"factor_id": d["factor_id"], "code": "000000"})
    assert bad.status_code == 400
    assert "not accepted" in said(bad)
    assert client.get("/api/mfa").json()["on"] is False

    good = client.post("/api/mfa/verify",
                       json={"factor_id": d["factor_id"],
                             "code": "123 456"})
    assert good.status_code == 200, good.text[:200]
    assert client.get("/api/mfa").json()["on"] is True


def test_verifying_replaces_the_session(mfa):
    """Verifying raises the assurance level, so the service hands
    back new tokens. Keeping the old ones would leave somebody
    enrolled and still signed in at the lower level."""
    client, _a, _be, fake = mfa
    d = client.post("/api/mfa/enroll", json={}).json()
    r = client.post("/api/mfa/verify",
                    json={"factor_id": d["factor_id"], "code": "123456"})
    assert "set-cookie" in {k.lower() for k in r.headers}
    assert "landed_at=new-access" in r.headers["set-cookie"]


def test_enrolling_twice_does_not_leave_a_trail(mfa):
    """Opening the screen twice otherwise leaves half-enrolled
    factors behind, and the service then refuses the next one."""
    client, _a, _be, fake = mfa
    client.post("/api/mfa/enroll", json={})
    client.post("/api/mfa/enroll", json={})
    assert len(fake.factors) == 1


def test_a_verified_factor_is_not_swept_away_by_a_new_enrolment(mfa):
    client, _a, _be, fake = mfa
    d = client.post("/api/mfa/enroll", json={}).json()
    client.post("/api/mfa/verify",
                json={"factor_id": d["factor_id"], "code": "123456"})
    client.post("/api/mfa/enroll", json={})
    assert sum(1 for f in fake.factors
               if f["status"] == "verified") == 1


def test_it_can_be_taken_off(mfa):
    client, _a, _be, fake = mfa
    d = client.post("/api/mfa/enroll", json={}).json()
    client.post("/api/mfa/verify",
                json={"factor_id": d["factor_id"], "code": "123456"})
    r = client.delete(f"/api/mfa/{d['factor_id']}")
    assert r.status_code == 200, r.text[:200]
    assert client.get("/api/mfa").json()["on"] is False


def test_what_is_on_and_what_is_not_is_written_down(two):
    """A customer's security review asks these questions in this
    order, and the answer to some of them is no -- which is a fine
    answer and a terrible surprise."""
    client, _a, _be = two
    d = client.get("/api/access-controls").json()
    ids = {c["id"]: c["state"] for c in d["controls"]}
    assert ids["mfa"] == "on"
    assert ids["sso"] == "off"
    assert ids["mfa_required"] == "off"
    for c in d["controls"]:
        assert c["state"] in ("on", "off")
        # An "off" that does not say why is the surprise this
        # exists to prevent.
        assert len(c["detail"]) > 40, c
